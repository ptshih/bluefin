// Tests for src/db.mjs: writer/reader round trip and every failure mode in sqlite-spec section 5.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { fileURLToPath } from 'node:url';

import { readLayers } from '../src/db.mjs';
import { requirePython3, writeTestDb } from './helpers/db.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SCHEMA_PATH = path.join(ROOT, 'scripts', 'schema.sql');
const FIXTURE_PATH = fileURLToPath(new URL('./fixtures/public-layer.json', import.meta.url));
const RENTCAST_PATH = fileURLToPath(new URL('./fixtures/rentcast-layer.json', import.meta.url));
const ZILLOW_PATH = fileURLToPath(new URL('./fixtures/zillow-layer.json', import.meta.url));

const PUBLIC_FIXTURE = JSON.parse(await readFile(FIXTURE_PATH, 'utf8'));
const RENTCAST_FIXTURE = JSON.parse(await readFile(RENTCAST_PATH, 'utf8'));
const ZILLOW_FIXTURE = JSON.parse(await readFile(ZILLOW_PATH, 'utf8'));
const SCHEMA_SQL = await readFile(SCHEMA_PATH, 'utf8');

function assertStandardDbError(fn, dbPath) {
  assert.throws(fn, (err) => {
    assert.ok(err instanceof Error);
    assert.ok(err.message.includes(dbPath), `error should name file ${dbPath}: ${err.message}`);
    assert.ok(
      err.message.includes('python3 scripts/public_fetch.py && python3 scripts/layer_public.py'),
      `error should include build commands: ${err.message}`,
    );
    assert.ok(err.message.includes('docs/data.md'), `error should reference docs/data.md: ${err.message}`);
    return true;
  });
}

describe('src/db.mjs round trip', () => {
  test('fixture layers round-trip identically through bluefin_db.py and readLayers', async (t) => {
    if (!requirePython3(t)) return;
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-rt-'));
    try {
      const dbPath = await writeTestDb(dir, [
        ['public', PUBLIC_FIXTURE],
        ['zillow', ZILLOW_FIXTURE],
        ['rentcast', RENTCAST_FIXTURE],
      ]);

      const { publicLayer, paidLayers } = readLayers(dbPath);
      assert.equal(JSON.stringify(publicLayer), JSON.stringify(PUBLIC_FIXTURE));
      // Paid layers are returned ordered by layers.name ASC.
      assert.deepEqual(paidLayers.map((l) => l.meta.layer), ['rentcast', 'zillow']);
      assert.equal(JSON.stringify(paidLayers[0]), JSON.stringify(RENTCAST_FIXTURE));
      assert.equal(JSON.stringify(paidLayers[1]), JSON.stringify(ZILLOW_FIXTURE));
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe('src/db.mjs failure cases (sqlite-spec section 5)', () => {
  test('missing file gives the one message', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-miss-'));
    try {
      const dbPath = path.join(dir, 'bluefin.db');
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('zero-byte file gives the one message', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-zero-'));
    try {
      const dbPath = path.join(dir, 'bluefin.db');
      await writeFile(dbPath, '');
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('schema only (no layers) gives the one message', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-schema-'));
    try {
      const dbPath = path.join(dir, 'bluefin.db');
      const db = new DatabaseSync(dbPath);
      db.exec(SCHEMA_SQL);
      db.close();
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('public row with zero homes gives the one message', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-empty-homes-'));
    try {
      const dbPath = path.join(dir, 'bluefin.db');
      const db = new DatabaseSync(dbPath);
      db.exec(SCHEMA_SQL);
      db.prepare('INSERT INTO layers (name, rows, meta) VALUES (?, ?, ?)').run(
        'public',
        0,
        JSON.stringify({ layer: 'public' }),
      );
      db.close();
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('wrong user_version gives the one message', async (t) => {
    if (!requirePython3(t)) return;
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-ver-'));
    try {
      const dbPath = await writeTestDb(dir, [['public', PUBLIC_FIXTURE]]);
      const db = new DatabaseSync(dbPath);
      db.exec('PRAGMA user_version = 2');
      db.close();
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('row count mismatch (public or paid) gives the one message', async (t) => {
    if (!requirePython3(t)) return;
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-mismatch-'));
    try {
      const dbPath = await writeTestDb(dir, [
        ['public', PUBLIC_FIXTURE],
        ['rentcast', RENTCAST_FIXTURE],
      ]);

      // Paid layer row count mismatch
      const db1 = new DatabaseSync(dbPath);
      db1.prepare("DELETE FROM facts WHERE layer = 'rentcast' AND seq = 0").run();
      db1.close();
      assertStandardDbError(() => readLayers(dbPath), dbPath);

      // Re-import clean, then break public layer row count
      await writeTestDb(dir, [['rentcast', RENTCAST_FIXTURE]]);
      const db2 = new DatabaseSync(dbPath);
      db2.prepare("UPDATE layers SET rows = rows + 1 WHERE name = 'public'").run();
      db2.close();
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('facts for a layer with no layers row give the one message', async (t) => {
    if (!requirePython3(t)) return;
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-orphan-'));
    try {
      const dbPath = await writeTestDb(dir, [
        ['public', PUBLIC_FIXTURE],
        ['rentcast', RENTCAST_FIXTURE],
      ]);
      const db = new DatabaseSync(dbPath);
      db.prepare("DELETE FROM layers WHERE name = 'rentcast'").run();
      db.close();
      assertStandardDbError(() => readLayers(dbPath), dbPath);
      assert.throws(() => readLayers(dbPath), /no layers row/);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('structural damage that still reads is refused by quick_check', async (t) => {
    if (!requirePython3(t)) return;
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-quick-'));
    try {
      const dbPath = await writeTestDb(dir, [
        ['public', PUBLIC_FIXTURE],
        ['rentcast', RENTCAST_FIXTURE],
      ]);
      // Point page 2's free-space list at junk. Every row still reads, so only
      // PRAGMA quick_check notices.
      const bytes = await readFile(dbPath);
      const pageSize = bytes.readUInt16BE(16) === 1 ? 65536 : bytes.readUInt16BE(16);
      bytes.writeUInt16BE(0x0ff0, pageSize + 1);
      await writeFile(dbPath, bytes);
      assertStandardDbError(() => readLayers(dbPath), dbPath);
      assert.throws(() => readLayers(dbPath), /quick_check/);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('corrupt non-sqlite file gives the one message', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-db-corrupt-'));
    try {
      const dbPath = path.join(dir, 'bluefin.db');
      await writeFile(dbPath, 'this is not a sqlite database file at all');
      assertStandardDbError(() => readLayers(dbPath), dbPath);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});
