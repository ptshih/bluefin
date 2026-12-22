// Read-only SQLite loader for Bluefin's data/bluefin.db.
// Uses node:sqlite's DatabaseSync (the class name exported in both Node 24 and 26).
import { DatabaseSync } from 'node:sqlite';

const EXPECTED_USER_VERSION = 1;

export function formatDatabaseError(dbPath, detail) {
  return (
    `Cannot load Bluefin database ${dbPath} (${detail}). ` +
    'Build a public-only database with: ' +
    'python3 scripts/public_fetch.py && python3 scripts/layer_public.py ' +
    '(then python3 scripts/layer_rentcast.py && python3 scripts/layer_zillow.py if you have raw paid replies; see docs/data.md).'
  );
}

export function readLayers(dbPath) {
  let db = null;
  try {
    db = new DatabaseSync(dbPath, { readOnly: true });

    const uvRow = db.prepare('PRAGMA user_version').get();
    const userVersion = uvRow ? uvRow.user_version : null;
    if (userVersion !== EXPECTED_USER_VERSION) {
      throw new Error(`unexpected user_version ${userVersion}, expected ${EXPECTED_USER_VERSION}`);
    }

    const quickCheck = db.prepare('PRAGMA quick_check').all();
    if (quickCheck.length !== 1 || quickCheck[0].quick_check !== 'ok') {
      const msg = quickCheck.map((r) => r.quick_check).join('; ') || 'empty result';
      throw new Error(`PRAGMA quick_check failed: ${msg}`);
    }

    const layerRows = db.prepare('SELECT name, rows, meta FROM layers ORDER BY name ASC').all();
    const publicRow = layerRows.find((r) => r.name === 'public');
    if (!publicRow) {
      throw new Error('missing required public layer row');
    }

    const orphan = db.prepare(
      'SELECT layer FROM facts WHERE layer NOT IN (SELECT name FROM layers) LIMIT 1',
    ).get();
    if (orphan) {
      throw new Error('facts exist for a layer that has no layers row');
    }

    const homes = [];
    for (const row of db.prepare('SELECT data FROM homes ORDER BY seq ASC').iterate()) {
      homes.push(JSON.parse(row.data));
    }
    if (homes.length !== publicRow.rows) {
      throw new Error(`layer "public" row count mismatch: recorded ${publicRow.rows}, found ${homes.length}`);
    }
    if (homes.length === 0) {
      throw new Error('public layer has 0 homes');
    }
    const publicLayer = {
      meta: JSON.parse(publicRow.meta),
      homes,
    };

    const paidLayers = [];
    const factsStmt = db.prepare('SELECT home_id, data FROM facts WHERE layer = ? ORDER BY seq ASC');
    for (const layerRow of layerRows) {
      if (layerRow.name === 'public') continue;
      const entries = [];
      for (const row of factsStmt.iterate(layerRow.name)) {
        entries.push([row.home_id, JSON.parse(row.data)]);
      }
      if (entries.length !== layerRow.rows) {
        throw new Error(
          `layer "${layerRow.name}" row count mismatch: recorded ${layerRow.rows}, found ${entries.length}`,
        );
      }
      paidLayers.push({
        meta: JSON.parse(layerRow.meta),
        facts: Object.fromEntries(entries),
      });
    }

    return { publicLayer, paidLayers };
  } catch (err) {
    throw new Error(formatDatabaseError(dbPath, err?.message || String(err)), { cause: err });
  } finally {
    if (db) {
      try {
        db.close();
      } catch {
        // Ignore close errors after an earlier failure.
      }
    }
  }
}
