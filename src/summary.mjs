// Compact, model-facing summary of Palo Alto v2 home_details output.
// Pure; used by the MCP server.

import {
  BUILDING_RECORD_PROPERTY_TYPES,
  PUBLIC_SOURCE_SET,
  WITHHELD_DESCRIPTION,
  formatPermitText,
  isActiveListing,
} from './store.mjs';

function humanSource(src) {
  if (!src) return '';
  if (src === 'zillow') return 'Zillow';
  if (src === 'rentcast' || src === 'rentcastProperties' || src === 'rentcastListings') return 'RentCast';
  if (PUBLIC_SOURCE_SET.has(src)) return 'city';
  return src;
}

// A conflict value is normally a number or string; a listing object prints as kind and price.
function conflictValueText(v) {
  if (v && typeof v === 'object') {
    const kind = v.kind === 'rent' ? 'for rent' : v.kind === 'sale' ? 'for sale' : 'listing';
    return typeof v.price === 'number' ? `${kind} at $${v.price.toLocaleString('en-US')}` : kind;
  }
  return v;
}

function formatNum(n) {
  return typeof n === 'number' && Number.isFinite(n) ? n.toLocaleString('en-US') : String(n);
}

function formatTagYears(t) {
  if (Array.isArray(t.years) && t.years.length > 0) return t.years.join(', ');
  return t.year != null ? String(t.year) : '';
}

function formatListing(listing) {
  if (!isActiveListing(listing)) return '';
  if (typeof listing === 'string') return `listed ${listing}`;
  const kind = listing.kind ?? listing.type ?? listing.status;
  if (kind !== 'sale' && kind !== 'rent') return '';
  const price = typeof listing.price === 'number' && Number.isFinite(listing.price)
    ? ` $${formatNum(listing.price)}${kind === 'rent' ? '/mo' : ''}`
    : '';
  const dateStr = listing.date ?? listing.listedDate;
  const date = dateStr ? ` (${dateStr})` : '';
  if (listing.scope === 'building address') {
    return `Listing at this address (unit not given): for ${kind}${price}${date}`;
  }
  return `listed for ${kind}${price}${date}`;
}

function hasActiveListing(h) {
  if (isActiveListing(h.facts?.listing)) return true;
  const groups = h.listsBySource?.listings ?? [{ items: h.facts?.listings }];
  return groups.some((grp) => (Array.isArray(grp?.items) ? grp.items : []).some(
    (l) => typeof l?.status === 'string' && l.status.trim().toLowerCase() === 'active',
  ));
}

export function summarizeDetails(out) {
  if (!out || typeof out !== 'object') return 'No result.';
  if (out.kind === 'refusal') return out.refusal || 'Outside the City of Palo Alto.';
  if (out.kind === 'notFound') return out.notes?.[0] || 'No Palo Alto home found.';

  if (out.kind === 'candidates') {
    const lines = [`Multiple Palo Alto homes matched (${out.candidates?.length ?? 0} shown):`];
    for (const c of out.candidates ?? []) {
      const u = c.unit ? ` Unit ${c.unit}` : '';
      lines.push(`- ${c.id} · ${c.address}${u}${c.neighborhood ? ` (${c.neighborhood})` : ''}`);
    }
    if (out.notes?.length) lines.push(out.notes.join(' '));
    return lines.join('\n');
  }

  const h = out.home;
  if (!h) return 'No home details available.';
  const unitText = h.unit ? ` ${h.unitType ? `${h.unitType} ` : '#'}${h.unit}` : '';
  const lines = [
    `${h.id} · ${h.address}${unitText}, Palo Alto, CA ${h.zip ?? ''} (${h.neighborhood ?? 'neighborhood unknown'}; city land use: ${h.use})`,
  ];
  if (h.buildingNote) lines.push(h.buildingNote);

  // A home with nothing listed now says so; Zillow's raw status key alone reads as a status.
  const zStatus = typeof h.facts?.zillowStatus === 'string' ? h.facts.zillowStatus.toLowerCase() : '';
  const listedNow = hasActiveListing(h) || zStatus === 'for_sale' || zStatus === 'for_rent';
  if (!listedNow) {
    const soldNote = zStatus === 'sold' || zStatus === 'recently_sold' ? ` Zillow marks it ${zStatus.replace('_', ' ')}.` : '';
    lines.push(`Status: no active listing on file (listings are a snapshot, not a live feed).${soldNote}`);
  }
  const partialSaleDates = new Set();
  for (const grp of h.listsBySource?.sales ?? [{ items: h.facts?.sales }]) {
    for (const sale of Array.isArray(grp?.items) ? grp.items : []) {
      if (sale?.partial === true && sale.date) partialSaleDates.add(sale.date);
    }
  }
  // Only a city parcel's lot is the whole parcel's; a paid source's figure may be the unit's own.
  const lotIsParcel = h.sources?.lotSqft === 'cityParcels' || h.sources?.lotSqft === 'cityParcelOutlines';
  const sharedLot = lotIsParcel && typeof h.facts?.parcelHomes === 'number' && h.facts.parcelHomes > 1
    ? ` (whole parcel, shared by ${h.facts.parcelHomes} addresses)`
    : '';

  const isBldg = BUILDING_RECORD_PROPERTY_TYPES.has(h.facts?.propertyType);
  const skipInlineKeys = new Set(['description', 'priceHistory', 'sales', 'listings', 'taxAssessments', 'propertyTaxes']);
  const factEntries = [];
  for (const [k, v] of Object.entries(h.facts ?? {})) {
    if (v === null || v === undefined) continue;
    if (skipInlineKeys.has(k)) continue;
    if (k === 'zillowStatus' && !listedNow) continue;
    const src = h.sources?.[k];
    if (k === 'lotSqft' && sharedLot) {
      factEntries.push(`lotSqft=${v}${sharedLot}${src ? ` [${src}]` : ''}`);
      continue;
    }
    if (k === 'zestimate') {
      factEntries.push(`Zillow estimate (not a price)=$${formatNum(v)}${src ? ` [${src}]` : ''}`);
      continue;
    }
    if (k === 'listing') {
      const listStr = formatListing(v) || JSON.stringify(v);
      factEntries.push(`listing=${listStr}${src ? ` [${src}]` : ''}`);
      continue;
    }
    if (k === 'lastSalePrice') {
      const datePart = h.facts?.lastSaleDate ? ` (${h.facts.lastSaleDate})` : ' (date unknown)';
      factEntries.push(`lastSalePrice=$${formatNum(v)}${datePart}${src ? ` [${src}]` : ''}`);
      continue;
    }
    if (k === 'hoaFee') {
      factEntries.push(`hoaFee=$${formatNum(v)}/mo${src ? ` [${src}]` : ''}`);
      continue;
    }
    if (k === 'propertyType') {
      factEntries.push(`propertyType=${v}${isBldg ? ' (building record)' : ''}${src ? ` [${src}]` : ''}`);
      continue;
    }
    if (k === 'unitCount') {
      factEntries.push(`unitCount=${v}${isBldg ? ' (building record)' : ''}${src ? ` [${src}]` : ''}`);
      continue;
    }
    const shown = typeof v === 'object' ? JSON.stringify(v) : String(v);
    factEntries.push(`${k}=${shown}${src ? ` [${src}]` : ''}`);
  }
  if (factEntries.length) lines.push(`Facts: ${factEntries.join('; ')}.`);

  const srcDisplay = (key) => humanSource(h.sources?.[key]) || 'source unknown';
  const getListGroups = (key) => {
    const bySource = h.listsBySource?.[key];
    if (Array.isArray(bySource) && bySource.length > 0) return bySource;
    const single = h.facts?.[key];
    if (Array.isArray(single) && single.length > 0) {
      return [{ source: h.sources?.[key] || null, items: single }];
    }
    return [];
  };

  if (typeof h.facts?.description === 'string' && h.facts.description.trim()) {
    const pastNote = listedNow ? '' : ', from a past listing; not listed now';
    lines.push(`Description (${srcDisplay('description')}${pastNote}): ${h.facts.description}`);
  }
  for (const grp of getListGroups('priceHistory')) {
    if (!grp.items?.length) continue;
    lines.push(`Price history (${humanSource(grp.source) || 'source unknown'}):`);
    for (const ev of grp.items) {
      const priceStr = typeof ev.price === 'number' && Number.isFinite(ev.price) ? ` · $${formatNum(ev.price)}` : '';
      const transferNote = ev.date && partialSaleDates.has(ev.date) && /sold/i.test(String(ev.event ?? ''))
        ? ' — transfer (not a full-price sale)'
        : '';
      lines.push(`- ${ev.date ?? 'unknown date'} · ${ev.event ?? 'event'}${priceStr}${transferNote}`);
    }
  }
  for (const grp of getListGroups('sales')) {
    if (!grp.items?.length) continue;
    const saleText = grp.items
      .map((s) => `${s.date ?? 'unknown date'}${typeof s.price === 'number' ? ` $${formatNum(s.price)}` : ''}${s.partial === true ? ' — transfer (not a full-price sale)' : ''}`)
      .join('; ');
    lines.push(`Sales (${humanSource(grp.source) || 'source unknown'}): ${saleText}.`);
  }
  for (const grp of getListGroups('listings')) {
    if (!grp.items?.length) continue;
    lines.push(`Listings (${humanSource(grp.source) || 'source unknown'}):`);
    for (const l of grp.items) {
      const priceStr = typeof l.price === 'number' && Number.isFinite(l.price)
        ? ` $${formatNum(l.price)}${l.kind === 'rent' ? '/mo' : ''}`
        : '';
      const dates = [
        l.listedDate ? `listed ${l.listedDate}` : null,
        l.removedDate ? `removed ${l.removedDate}` : null,
        l.daysOnMarket != null ? `${l.daysOnMarket} DOM` : null,
        l.listingType || null,
      ].filter(Boolean).join(', ');
      const scopePrefix = l.scope === 'building address' ? 'Listing at this address (unit not given) · ' : '';
      lines.push(`- ${scopePrefix}${l.status ?? 'unknown'} ${l.kind ?? ''}${priceStr}${dates ? ` (${dates})` : ''}`.replace(/\s+/g, ' ').trim());
    }
  }
  for (const grp of getListGroups('taxAssessments')) {
    if (!grp.items?.length) continue;
    lines.push(`Tax assessments (${humanSource(grp.source) || 'source unknown'}):`);
    for (const a of grp.items) {
      const parts = [
        typeof a.total === 'number' ? `total $${formatNum(a.total)}` : null,
        typeof a.land === 'number' ? `land $${formatNum(a.land)}` : null,
        typeof a.improvements === 'number' ? `improvements $${formatNum(a.improvements)}` : null,
      ].filter(Boolean).join(', ');
      lines.push(`- ${a.year ?? 'unknown year'}: ${parts || 'unknown'}`);
    }
  }
  for (const grp of getListGroups('propertyTaxes')) {
    if (!grp.items?.length) continue;
    lines.push(`Property taxes (${humanSource(grp.source) || 'source unknown'}):`);
    for (const t of grp.items) {
      lines.push(`- ${t.year ?? 'unknown year'}: ${typeof t.total === 'number' ? `$${formatNum(t.total)}` : 'unknown'}`);
    }
  }

  if (h.tags?.length) {
    const tagText = (t) => {
      const yrs = formatTagYears(t);
      const note = t.note === '' ? WITHHELD_DESCRIPTION : t.note;
      return `${t.tag}${t.parcelWide ? ' on this parcel' : ''}${yrs ? ` (${yrs})` : ''}${note ? `: ${note}` : ''}`;
    };
    // A tag with a year comes from a permit filed that year, not from finished work.
    const permitTags = h.tags.filter((t) => formatTagYears(t));
    const parcelTags = h.tags.filter((t) => !formatTagYears(t));
    if (permitTags.length) lines.push(`Permit tags (permit year): ${permitTags.map(tagText).join('; ')}.`);
    if (parcelTags.length) lines.push(`Tags: ${parcelTags.map(tagText).join('; ')}.`);
  }
  if (h.permits?.length) {
    const total = h.permitCount ?? h.permits.length;
    const shownPermits = h.permits.slice(0, 10);
    const head = total > shownPermits.length ? `Permits (showing ${shownPermits.length} of ${total}):` : `Permits (${total}):`;
    lines.push(head);
    for (const p of shownPermits) {
      const val = p.value != null ? ` ($${formatNum(p.value)})` : '';
      const scopeTag = p.parcelWide ? ', parcel-wide' : '';
      lines.push(`- ${p.date ?? p.year ?? 'unknown date'} [${p.source}${scopeTag}] ${formatPermitText(p.text)}${val}`);
    }
  }
  if (h.conflicts?.length) {
    const conflictText = h.conflicts.map((cf) => (
      cf.note
        ? cf.note
        : `${cf.field}: ${cf.keptSource || h.sources?.[cf.field] || 'city'}=${conflictValueText(cf.kept ?? cf.public)} vs ${cf.source}=${conflictValueText(cf.paid)}`
    )).join('; ');
    lines.push(`Conflicts: ${conflictText}${conflictText.endsWith('.') ? '' : '.'}`);
  }
  const textNotes = (out.notes ?? []).filter((n) => !/^Showing \d+ newest of \d+ permits\.$/.test(n));
  if (textNotes.length) lines.push(`Notes: ${textNotes.join(' ')}`);
  return lines.join('\n');
}
