// Small verification helper invoked by scripts/test_rentcast.py to run src/store.mjs mergeLayers.
import { readFile } from 'node:fs/promises';
import { mergeLayers } from '../../src/store.mjs';

const [, , publicPath, paidPath] = process.argv;
if (!publicPath || !paidPath) {
  console.error('Usage: node merge_check.mjs <public.json> <paid.json>');
  process.exit(2);
}

const publicLayer = JSON.parse(await readFile(publicPath, 'utf8'));
const paidLayer = JSON.parse(await readFile(paidPath, 'utf8'));
const merged = mergeLayers(publicLayer, [paidLayer]);
process.stdout.write(JSON.stringify({
  homeCount: merged.homes.length,
  homes: merged.homes,
  meta: merged.meta,
}));
