// Shared test helper for building temporary SQLite databases via scripts/bluefin_db.py
// and gating database / real-data tests on python3 and data/bluefin.db availability.
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
export const DEFAULT_DATA_DIR = path.join(ROOT, 'data');
export const BLUEFIN_DB_SCRIPT = path.join(ROOT, 'scripts', 'bluefin_db.py');
export const REQUIRED_REAL_LAYERS = Object.freeze(['public', 'rentcast', 'zillow']);

let cachedPython3 = null;

function isRequireDataEnabled() {
  return process.env.BLUEFIN_REQUIRE_DATA === '1';
}

export function checkPython3() {
  if (cachedPython3 !== null) return cachedPython3;
  const res = spawnSync('python3', ['--version'], { stdio: 'pipe' });
  if (res.error || res.status !== 0) {
    const reason = res.error?.code === 'ENOENT'
      ? 'python3 not found'
      : `python3 unavailable (${res.error?.message || `exit ${res.status}`})`;
    cachedPython3 = { ok: false, reason };
  } else {
    cachedPython3 = { ok: true, reason: null };
  }
  return cachedPython3;
}

export function requirePython3(t) {
  const status = checkPython3();
  if (status.ok) return true;
  if (isRequireDataEnabled()) {
    throw new Error(`BLUEFIN_REQUIRE_DATA=1: ${status.reason}`);
  }
  t.skip(status.reason);
  return false;
}

export function checkRealData(dataDir = DEFAULT_DATA_DIR, requiredLayers = REQUIRED_REAL_LAYERS) {
  const dbPath = path.join(dataDir, 'bluefin.db');
  if (!existsSync(dbPath)) {
    return { ok: false, reason: `database not found: ${dbPath}` };
  }
  let db = null;
  try {
    db = new DatabaseSync(dbPath, { readOnly: true });
    const rows = db.prepare('SELECT name, rows FROM layers').all();
    const byName = new Map(rows.map((r) => [r.name, r.rows]));
    const missing = requiredLayers.filter((name) => !byName.has(name));
    if (missing.length > 0) {
      return {
        ok: false,
        reason: `database ${dbPath} is missing required layers: ${missing.join(', ')} (need ${requiredLayers.join(', ')})`,
      };
    }
    if ((byName.get('public') ?? 0) <= 0) {
      return { ok: false, reason: `database ${dbPath} has 0 public homes` };
    }
    return { ok: true, reason: null };
  } catch (err) {
    return { ok: false, reason: `cannot inspect database ${dbPath}: ${err?.message || String(err)}` };
  } finally {
    if (db) {
      try { db.close(); } catch { /* ignore */ }
    }
  }
}

export function requireRealData(t, dataDir = DEFAULT_DATA_DIR) {
  const status = checkRealData(dataDir);
  if (status.ok) return true;
  if (isRequireDataEnabled()) {
    throw new Error(`BLUEFIN_REQUIRE_DATA=1: ${status.reason}`);
  }
  t.skip(status.reason);
  return false;
}

/**
 * Import one or more [layerName, layerObject] entries into `<dataDir>/bluefin.db`
 * using scripts/bluefin_db.py (the single writer).
 */
export async function writeTestDb(dataDir, entries) {
  const dbPath = path.join(dataDir, 'bluefin.db');
  const stageDir = await mkdtemp(path.join(tmpdir(), 'bf-db-stage-'));
  try {
    for (let i = 0; i < entries.length; i++) {
      const [name, layerObj] = entries[i];
      const jsonPath = path.join(stageDir, `${i}-${name}.json`);
      await writeFile(jsonPath, JSON.stringify(layerObj), 'utf8');
      execFileSync('python3', [BLUEFIN_DB_SCRIPT, '--db', dbPath, 'import', name, jsonPath], {
        stdio: 'pipe',
      });
    }
    return dbPath;
  } finally {
    await rm(stageDir, { recursive: true, force: true });
  }
}
