import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';

/**
 * A native Modal draws over the whole chat, so every component that renders one has to register itself as covering it
 * (`useCoversChat`, see src/lib/useCover.ts), or a reply that lands while it is open is marked read. This reads the
 * source, so it catches a new Modal-based overlay that forgot to. It does not run anything on a device.
 */

const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const files = (dir: string): string[] => readdirSync(dir).flatMap((name) => {
  const path = join(dir, name);
  return statSync(path).isDirectory() ? files(path) : /\.tsx?$/.test(name) ? [path] : [];
});
const source = (path: string) => readFileSync(path, 'utf8');
const usesModal = (text: string) => /<Modal[\s>]/.test(text) || /import\s*\{[^}]*\bModal\b[^}]*\}\s*from\s*'react-native'/.test(text) || /from\s*'react-native-modal'/.test(text);

const OVERLAYS = ['components/MediaViewer.tsx', 'components/Sheet.tsx', 'features/checkpoints/CheckpointSheet.tsx'];

test('every component that renders a Modal registers as covering the chat', () => {
  const found = files(SRC).filter((f) => usesModal(source(f))).map((f) => relative(SRC, f).split('\\').join('/')).sort();
  assert.deepEqual(found, OVERLAYS, 'a Modal-based overlay was added or removed: add it here, and make it call useCoversChat');
  for (const name of OVERLAYS) {
    const text = source(join(SRC, name));
    assert.match(text, /import\s*\{\s*useCoversChat\s*\}\s*from\s*'[./]+\/lib\/useCover'/, `${name} imports useCoversChat`);
    assert.match(text, /\buseCoversChat\(\s*[^)\s]/, `${name} calls useCoversChat with when it is showing`);
  }
});

test('Sheet covers while it is visible or still leaving, and the others while they are showing', () => {
  assert.match(source(join(SRC, 'components/Sheet.tsx')), /useCoversChat\(visible \|\| mounted\)/);
  assert.match(source(join(SRC, 'components/MediaViewer.tsx')), /useCoversChat\(index !== null, 'viewer'\)/);
  assert.match(source(join(SRC, 'features/checkpoints/CheckpointSheet.tsx')), /useCoversChat\(visible, 'sheet'\)/);
});

test('the sidebar drawer is the only other cover, and only the sliding one', () => {
  const nav = source(join(SRC, 'components/AppNavigation.tsx'));
  assert.match(nav, /\.cover\('drawer'\)/);
  assert.doesNotMatch(nav, /setCovered/);
});

test('every screen that shows a Sheet gets it from components/Sheet, not a Modal of its own', () => {
  const own = files(SRC).filter((f) => !OVERLAYS.includes(relative(SRC, f).split('\\').join('/')) && usesModal(source(f)));
  assert.deepEqual(own, []);
});

test('the cover hook and the unread logic stay free of native imports', () => {
  const cover = source(join(SRC, 'lib/useCover.ts'));
  const imports = [...cover.matchAll(/from\s*'([^']+)'/g)].map((m) => m[1]);
  assert.deepEqual(imports, ['react', './store']);
  assert.doesNotMatch(source(join(SRC, 'lib/useUnread.ts')), /useCover|react-native/);
});
