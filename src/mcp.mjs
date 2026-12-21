// MCP server definition: two read-only offline text tools over Palo Alto home layers:
// - search_homes (slim search and breakdown)
// - home_details (full single-home record or multi-unit list)
import { readFileSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { McpServer } from '@modelcontextprotocol/server';
import { executeHomeDetails } from './details.mjs';
import { detailsOutputSchema, searchOutputSchema } from './output.mjs';
import { executeSlimSearch, LIST_RULE } from './slim.mjs';
import { formatBooleanPresenceNote, formatYearRange } from './store.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const DEFAULT_ICON_DIR = path.join(ROOT, 'src', 'icon');

export const SERVER_VERSION = '0.6.0';
export const TOOL_NAME = 'search_homes';
export const DETAILS_TOOL_NAME = 'home_details';

const ICON_SPECS = Object.freeze([
  { file: 'bluefin.svg', mimeType: 'image/svg+xml', sizes: ['any'] },
  { file: 'bluefin-64.png', mimeType: 'image/png', sizes: ['64x64'] },
  { file: 'bluefin-256.png', mimeType: 'image/png', sizes: ['256x256'] },
]);

let cachedDefaultIcons = null;

function formatIcons(buffers) {
  return ICON_SPECS.map((spec, i) => ({
    src: `data:${spec.mimeType};base64,${buffers[i].toString('base64')}`,
    mimeType: spec.mimeType,
    sizes: [...spec.sizes],
  }));
}

export async function loadServerIcons(iconDir = DEFAULT_ICON_DIR) {
  if (iconDir === DEFAULT_ICON_DIR && cachedDefaultIcons) return cachedDefaultIcons;
  const buffers = await Promise.all(ICON_SPECS.map((s) => readFile(path.join(iconDir, s.file))));
  const icons = formatIcons(buffers);
  if (iconDir === DEFAULT_ICON_DIR) cachedDefaultIcons = icons;
  return icons;
}

function loadServerIconsSync(iconDir = DEFAULT_ICON_DIR) {
  if (iconDir === DEFAULT_ICON_DIR && cachedDefaultIcons) return cachedDefaultIcons;
  const buffers = ICON_SPECS.map((s) => readFileSync(path.join(iconDir, s.file)));
  const icons = formatIcons(buffers);
  if (iconDir === DEFAULT_ICON_DIR) cachedDefaultIcons = icons;
  return icons;
}

function formatLayerCoverage(layerCoverage) {
  const byLayer = layerCoverage?.byLayer || {};
  const fieldCounts = layerCoverage?.fieldCounts || {};
  const m = layerCoverage?.totalHomes ?? 0;
  if (m <= 0) return null;
  const rc = byLayer.rentcast ?? 0;
  const z = byLayer.zillow ?? 0;
  const others = Object.entries(byLayer).filter(([k, v]) => k !== 'rentcast' && k !== 'zillow' && v > 0);
  const fmt = (n) => n.toLocaleString('en-US');

  const parts = [];
  if (rc > 0) {
    const fc = fieldCounts.rentcast || {};
    const bedsN = fc.beds || 0;
    const sqftN = fc.sqft || 0;
    const lastSale = Math.max(fc.lastSalePrice || 0, fc.lastSaleDate || 0);
    const taxAssess = fc.taxAssessments || 0;
    parts.push(`RentCast: beds for ${fmt(bedsN)}, living area for ${fmt(sqftN)}, a last sale for ${fmt(lastSale)}, tax assessments for ${fmt(taxAssess)}.`);
  }
  if (z > 0) {
    const fc = fieldCounts.zillow || {};
    const est = fc.zestimate || 0;
    const desc = fc.description || 0;
    parts.push(`Zillow: estimates for ${fmt(est)}, listing descriptions for ${fmt(desc)}.`);
  }
  if (others.length > 0) {
    parts.push(`Additional facts from ${others.map(([k, v]) => `${k} (${fmt(v)})`).join(', ')}.`);
  }
  if (parts.length === 0) return null;

  return {
    hasZillow: z > 0,
    text: `${parts.join(' ')} Homes without a field are unknown on those criteria.`,
  };
}

export function buildInstructions(layerCoverage = null) {
  const coverage = formatLayerCoverage(layerCoverage);
  const presenceNote = coverage ? formatBooleanPresenceNote(layerCoverage?.hasFalseBoolean) : '';
  const presencePart = presenceNote ? ` ${presenceNote}` : '';
  const zNote = coverage?.hasZillow ? " Zestimate is Zillow's estimate, not a price." : '';
  const layerSentence = coverage
    ? `Public city records cover every residential address. ${coverage.text}${presencePart}${zNote} Drive times, schools and FEMA flood data are not loaded yet.`
    : 'Layer 1 holds city address, parcel and permit records; interior facts, sales/listings, drive times, schools and FEMA flood data are not loaded yet.';
  const workflowParagraph =
    `Bluefin returns facts and draws nothing, so everything the user sees is in your reply. Call search_homes to find and count Palo Alto homes and follow each result's next stage. More than eight matches: reply in two or three sentences with the count, the split that matters and one narrowing question, naming at most three homes. Two to eight matches: show each home with its address, price or status and the one or two facts that make it fit, then ask which one to open. One match, a home the user picks, or a street address the user names: call home_details (pass \`address\` directly for a named address, without searching first) and present the home as a full listing. For one specific question about a home, call home_details and answer only that. ${LIST_RULE} Numbers and facts come from Bluefin records; if you add anything from the web, say it is from the web. An explicit user request for a full list wins over brevity.`;
  const dataParagraph = [
    'Bluefin covers every residential address in the City of Palo Alto, California, and nowhere else (including East Palo Alto and Stanford).',
    layerSentence,
    'It is read-only. Never guess missing facts. Permit tags mean a building permit record (issued, finaled or still an application) filed at that exact address or unit (a few are matched by parcel number when the address is written differently) was found in the covered files (city permits from 2011; January to June 2011 and July to December 2012 are missing; permits filed for a whole complex are not attached to its units); a missing tag does not mean the home lacks the feature. A tag\'s year is the permit\'s year, not when the work was finished.',
  ].join(' ');
  return `${workflowParagraph}\n\n${dataParagraph}`;
}

export const INSTRUCTIONS = buildInstructions();

export function buildToolDescription(permitYears = null, layerCoverage = null) {
  const city = formatYearRange(permitYears?.cityPermits);
  const state = formatYearRange(permitYears?.stateA2);
  const yearsText = city !== 'none'
    ? `${city}; January to June 2011 and July to December 2012 are missing${state !== 'none' ? `; state Table A2 ${state}` : ''}`
    : 'from 2011; January to June 2011 and July to December 2012 are missing';
  const coverage = formatLayerCoverage(layerCoverage);
  const presenceNote = coverage ? formatBooleanPresenceNote(layerCoverage?.hasFalseBoolean) : '';
  const presencePart = presenceNote ? ` ${presenceNote}` : '';
  const zNote = coverage?.hasZillow ? " Zestimate (`minValue`/`maxValue`) is Zillow's estimate, not a listing or sale price." : '';
  const ruleSentence =
    'Find and count Palo Alto homes; draws nothing. Follow each result\'s `next` field: narrow in two or three sentences when more than eight match, give a short list when two to eight match, and call `home_details` for one home (an explicit request for a full list wins over brevity). Present homes as each result\'s last line says.';
  const dataParagraph = coverage
    ? `${ruleSentence} Public city records hold every residential address in the City of Palo Alto, California with parcel facts (lot size, year built, effective year, zoning, land use, historic status, flag lot, near-creek) and building permit tags. ${coverage.text}${presencePart}${zNote} Use \`minListPrice\`/\`maxListPrice\` with \`listed\` for active listing asking prices. Drive times, schools and FEMA flood data are not loaded yet. Covers nowhere else, including East Palo Alto and Stanford.`
    : `${ruleSentence} Bluefin holds every residential address in the City of Palo Alto, California with public parcel facts (lot size, year built, effective year, zoning, land use, historic status, flag lot, near-creek) and building permit tags. Interior facts (beds, baths, size, garage, sales/listings), drive times, schools and FEMA flood data are not loaded yet, so interior or sale filters return homes as unknown. Covers nowhere else, including East Palo Alto and Stanford.`;
  return [
    dataParagraph,
    'Turn requests into structured criteria: `text` matches only street, neighborhood and tag words (unmatched go to `unplaced`); `describes` matches whole words (plural-folded) in listing descriptions (missing descriptions are unknown). Use `permitFrom`/`permitTo` as the default year range for permit tags, or `permitWindows` per tag (e.g. "kitchen remodel around 2013 and a new roof around 2019" becomes `permitWindows:[{tag:"kitchen-remodel",from:2012,to:2014},{tag:"reroof",from:2018,to:2020}]`). Use `aroundYear`/`aroundLotSqft`/`aroundSqft` for approximate targets. Use the breakdown to narrow large sets. For a named address, call `home_details`.',
    `Cite sources and note conflicts (city parcel values win over paid layers). Permit tags (ADU, solar, remodel) mean a building permit record (issued, finaled or still an application) filed at that exact address or unit (a few are matched by parcel number when the address is written differently) was found in the city's files (${yearsText}); permits filed for a whole complex are not attached to its units and older work is unrecorded, so cite permit years and never claim a home lacks a feature. No crime, school-assignment or resident data.`,
  ].join('\n\n');
}

export function buildDetailsToolDescription(permitYears = null, layerCoverage = null) {
  const city = formatYearRange(permitYears?.cityPermits);
  const yearsText = city !== 'none'
    ? `${city}; January to June 2011 and July to December 2012 are missing`
    : 'from 2011; January to June 2011 and July to December 2012 are missing';
  const coverage = formatLayerCoverage(layerCoverage);
  const paidPart = coverage
    ? ` ${coverage.text}${coverage.hasZillow ? " Zestimate is Zillow's estimate, not a price." : ''}`
    : '';
  return `Everything Bluefin holds on one Palo Alto home, by \`id\` from search_homes or by a street \`address\` the user names (optional \`unit\`). Use it to open one home as a full listing or to answer one specific question about it. An address with several homes returns its units to choose from. Draws nothing. Returns every held fact with its source, up to 30 newest permits (each a building permit record (issued, finaled or still an application) filed at that exact address or unit (a few are matched by parcel number when the address is written differently); city files ${yearsText}; total \`permitCount\`; parcel-wide permits are labeled; permits filed for a whole complex are not attached to its units), and any source conflicts.${paidPart} Auto-corrects an exact house number only for an unknown street name within one edit of a unique Palo Alto street with the same directional; otherwise returns candidates without guessing.`;
}

const READ_ONLY_ANNOTATIONS = Object.freeze({
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
});

function filterNamesOf(query) {
  if (!query || typeof query !== 'object') return [];
  return Object.keys(query).filter((k) => query[k] !== undefined).sort();
}

function safeLog(logFn, entry) {
  try {
    if (typeof logFn === 'function') logFn(JSON.stringify(entry));
  } catch {
    // Logging must never break a tool call.
  }
}

export function createMcpServer({
  querySchema,
  detailsSchema,
  runSearch,
  runDetails,
  permitYears = null,
  layerCoverage = null,
  icons = null,
  log = console.log,
}) {
  const resolvedIcons = Array.isArray(icons) ? icons : loadServerIconsSync();

  const server = new McpServer(
    { name: 'bluefin', version: SERVER_VERSION, icons: resolvedIcons },
    { instructions: buildInstructions(layerCoverage) },
  );

  server.registerTool(TOOL_NAME, {
    title: 'Search Palo Alto homes',
    description: buildToolDescription(permitYears, layerCoverage),
    inputSchema: querySchema,
    outputSchema: searchOutputSchema,
    annotations: READ_ONLY_ANNOTATIONS,
  }, async (query) => {
    const started = performance.now();
    const filters = filterNamesOf(query);
    let result;
    try {
      result = await executeSlimSearch(runSearch, query);
    } catch (err) {
      safeLog(log, {
        event: 'tool_call',
        tool: TOOL_NAME,
        outcome: 'error',
        filters,
        ms: Math.max(0, Math.round(performance.now() - started)),
      });
      throw err;
    }
    const ms = Math.max(0, Math.round(performance.now() - started));
    if (!result.ok) {
      safeLog(log, {
        event: 'tool_call',
        tool: TOOL_NAME,
        outcome: 'error',
        filters,
        ms,
      });
      return { isError: true, content: [{ type: 'text', text: result.error }] };
    }
    const sc = result.structuredContent;
    const outcome = sc?.refusal ? 'refusal' : (sc?.next?.stage ?? 'none');
    safeLog(log, {
      event: 'tool_call',
      tool: TOOL_NAME,
      outcome,
      matched: sc?.counts?.matched ?? 0,
      unknown: sc?.counts?.unknown ?? 0,
      filters,
      ms,
    });
    return {
      structuredContent: sc,
      content: [{ type: 'text', text: result.text }],
    };
  });

  server.registerTool(DETAILS_TOOL_NAME, {
    title: 'Palo Alto home details',
    description: buildDetailsToolDescription(permitYears, layerCoverage),
    inputSchema: detailsSchema,
    outputSchema: detailsOutputSchema,
    annotations: READ_ONLY_ANNOTATIONS,
  }, async (query) => {
    const started = performance.now();
    const filters = filterNamesOf(query);
    let res;
    try {
      res = await executeHomeDetails({ runSearch, runDetails }, query);
    } catch (err) {
      safeLog(log, {
        event: 'tool_call',
        tool: DETAILS_TOOL_NAME,
        outcome: 'error',
        filters,
        ms: Math.max(0, Math.round(performance.now() - started)),
      });
      throw err;
    }
    const ms = Math.max(0, Math.round(performance.now() - started));
    const outcome = res?.isError ? 'error' : (res?.structuredContent?.kind ?? 'error');
    safeLog(log, {
      event: 'tool_call',
      tool: DETAILS_TOOL_NAME,
      outcome,
      filters,
      ms,
    });
    return res;
  });

  return server;
}
