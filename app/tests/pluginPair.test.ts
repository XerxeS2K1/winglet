import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { load } from './helpers/serverUpdateHarness.ts';
import { apiHarness } from './helpers/apiHarness.ts';

const source = (path: string) => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8');
const { pluginBehind } = load('lib/pluginPair.ts', { './version': load('lib/version.ts', {}) });

test('the plugin counts as behind only when this app is newer', () => {
  assert.equal(pluginBehind('0.13.0', '0.12.12'), true);
  assert.equal(pluginBehind('0.13.1', '0.13.0'), true);
  assert.equal(pluginBehind('0.13.0', '0.13.0'), false);
  assert.equal(pluginBehind('0.12.12', '0.13.0'), false);   // a plugin ahead of the app is the app's own update
  assert.equal(pluginBehind('0.9.0', '0.10.0'), false);     // compared as numbers, not text
  assert.equal(pluginBehind('0.10.0', '0.9.0'), true);
});

test('missing or odd versions never raise the alarm', () => {
  for (const [app, plugin] of [[undefined, '0.12.12'], ['0.13.0', undefined], ['', '0.12.12'], ['0.13.0', null], ['0.13.0-beta.1', '0.12.12'], ['0.13.0', 'dev']] as any[])
    assert.equal(pluginBehind(app, plugin), false, `${app} / ${plugin}`);
});

test('every request tells the server which app it comes from', async () => {
  const h = apiHarness({ appVersion: '0.13.0' });
  await h.api.api({ id: 's', url: 'https://box.example', token: 'fake', deviceId: 'd' }, '/api/chats');
  assert.equal(h.calls[0].headers['X-Winglet-App'], '0.13.0');
});

test('an app that does not know its version sends no header at all', async () => {
  const h = apiHarness({ appVersion: undefined });
  await h.api.api({ id: 's', url: 'https://box.example', token: 'fake', deviceId: 'd' }, '/api/chats');
  assert.equal('X-Winglet-App' in h.calls[0].headers, false);
});

test('the Server screen offers the plugin update whenever the server has a newer release', () => {
  const screen = source('app/server.tsx');
  assert.match(screen, /canControl && wingletReady\(updates\)/);
  assert.match(screen, /onUpdate=\{\(\) => setConfirm\('winglet'\)\}/);
  assert.match(screen, /winglet: \{ title: 'Update the Winglet plugin\?'/);
  assert.match(screen, /what === 'winglet' \? updates\?\.winglet\.latest_release\?\.version/);   // names the version the server expects
});

test('the Server screen and the bot tab both say when the plugin is behind the app', () => {
  assert.match(source('app/server.tsx'), /<PluginBehindNotice server=\{server\} onServerScreen \/>/);
  assert.match(source('app/(tabs)/agent.tsx'), /<PluginBehindNotice server=\{server\} \/>/);
  const notice = source('components/PluginBehindNotice.tsx');
  assert.match(notice, /isOwner\(rt\)/);                              // a member cannot update the plugin, so is not asked to
  assert.match(notice, /pluginBehind\(app, plugin\)/);
  assert.match(notice, /router\.push\('\/server'\)/);
});
