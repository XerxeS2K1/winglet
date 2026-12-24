import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, normalize, relative } from 'node:path';
import vm from 'node:vm';
import { test } from 'node:test';
import ts from 'typescript';
import { createStore } from 'zustand/vanilla';
import { fileURLToPath } from 'node:url';
import { harness } from './helpers/storeHarness.ts';
import { hookRuntime } from './helpers/hookHarness.ts';

/**
 * These run the real useUnread.ts (useReadMarks, useUnreadOf, useUnreadTotal) against the real app store, the real
 * read-mark timer and the real push-prefs store. Only the network, the clock, React's hooks and the lock/prefs stores
 * are stood in for. Nothing here proves behaviour on a device.
 */

const SRC = fileURLToPath(new URL('../src/lib/', import.meta.url));
const transpile = (file: string) => ts.transpileModule(readFileSync(join(SRC, file), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;

type Req = { path: string; method: string; body?: any };

function rig() {
  const h = harness();
  // A clock that only moves when the test says so.
  const timers = new Map<number, { fn: () => void; at: number }>();
  let now = 0, nextId = 0;
  const clock = {
    setTimeout: (fn: () => void, ms: number) => { timers.set(++nextId, { fn, at: now + ms }); return nextId; },
    clearTimeout: (id: number) => { timers.delete(id); },
  };
  const advance = async (ms: number) => {
    const end = now + ms;
    for (;;) {
      const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      timers.delete(due[0]);
      now = Math.max(now, due[1].at);
      due[1].fn();
      await h.tick();
    }
    now = end;
    await h.tick();
  };

  // The network: every call is recorded; tests change `answer` to script the server.
  const requests: Req[] = [];
  const answer: { prefs: (() => any) | null; read: ((position: number) => any) | null } = { prefs: () => ({ prefs: { muted: {} } }), read: null };
  const request = async (_server: any, path: string, init?: any) => {
    const body = init?.body ? JSON.parse(init.body) : undefined;
    requests.push({ path, method: init?.method ?? 'GET', body });
    if (path === '/api/push/prefs' && (init?.method ?? 'GET') === 'GET') { if (!answer.prefs) throw new Error('offline'); return answer.prefs(); }
    if (path.endsWith('/read')) { if (!answer.read) return {}; return answer.read(body.position); }
    return { items: [], pending: 0, messages: [], deleted_ids: [] };
  };
  h.setRequest(request);
  const reads = () => requests.filter((r) => r.path.endsWith('/read')).map((r) => r.body.position);
  const prefsLoads = () => requests.filter((r) => r.path === '/api/push/prefs' && r.method === 'GET').length;

  const module = (file: string, imports: Record<string, any>) => {
    const exports: any = {};
    vm.runInNewContext(transpile(file), {
      exports, ...clock, Date,
      require: (id: string) => { if (id in imports) return imports[id]; throw new Error(`Unexpected import ${id} in ${file}`); },
    });
    return exports;
  };
  const hook = (store: any) => Object.assign((select: (s: any) => any) => select(store.getState()), store);
  const unread = module('unread.ts', {});
  const readMark = module('readMark.ts', { './unread': unread });
  const chatOrganization = module('chatOrganization.ts', {});
  const create = (fn: any) => hook(createStore(fn));
  const pushPrefs = module('pushPrefs.ts', { zustand: { create }, './api': { api: request } });
  const prefsStore = createStore<any>(() => ({ prefs: { archivedChats: [] as string[] } }));
  const appHook = hook(h.store);

  // React's hooks, run by a minimal runtime: the one for useReadMarks lives on (its effect), the others render once.
  let current = hookRuntime();
  const react = {
    useEffect: (...a: any[]) => (current.react.useEffect as any)(...a),
    useCallback: (...a: any[]) => (current.react.useCallback as any)(...a),
  };
  const hooks = module('useUnread.ts', {
    react, './api': { api: request }, './chatOrganization': chatOrganization, './prefs': { usePrefs: hook(prefsStore) },
    './readMark': readMark, './pushPrefs': pushPrefs, './store': { useApp: appHook }, './unread': unread,
  });
  const marksRuntime = hookRuntime();
  const lock = createStore<{ locked: boolean }>(() => ({ locked: false }));
  const mounted = { on: false };
  const mount = () => { current = marksRuntime; mounted.on = true; marksRuntime.render(() => hooks.useReadMarks(lock)); };
  const unmount = () => { marksRuntime.unmount(); mounted.on = false; };
  const render = <T>(fn: () => T): T => { current = hookRuntime(); return current.render(fn); };

  const state = () => h.store.getState();
  const chatOf = (id: string) => state().runtime.s.chats[id];
  /** A bot with a mute list and two chats, a and b, both with a reply nobody has read. */
  async function start(chats: any[] = [{ id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 3 }, { id: 'b', kind: 'chat', title: 'B', reply_pos: 9, read_pos: 4 }]) {
    await h.connect();
    state().setVisibleChat(undefined);
    h.event({ type: 'hello', chats, pending: 0 });
    await h.tick();
    h.store.setState((st: any) => ({ runtime: { ...st.runtime, s: { ...st.runtime.s, info: { features: { mute: true } } } } }));
  }
  const chatEvent = (chat: any) => h.event({ type: 'chat.update', chat_id: chat.id, chat: { kind: 'chat', title: chat.id, ...chat } });
  return { h, state, chatOf, start, mount, unmount, render, hooks, lock, prefsStore, pushPrefs, advance, requests, reads, prefsLoads, answer, chatEvent, timers, unread, readMark, module, appHook };
}

const A = { serverId: 's', chatId: 'a' };
const B = { serverId: 's', chatId: 'b' };
const SEND = 800; // READ_MARK_DELAY_MS

// ---- presence: set on focus, cleared on blur -------------------------------------------------------------------------

test('focus marks the chat once after the delay; the same position is not sent twice', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND - 1);
  assert.deepEqual(r.reads(), [], 'nothing before the delay');
  await r.advance(1);
  assert.deepEqual(r.reads(), [5]);
  r.h.store.setState({ toasts: [] }); // unrelated store writes
  r.chatEvent({ id: 'b', reply_pos: 9, read_pos: 4, title: 'B2' });
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), [5], 'still one call');
  r.unmount();
});

test('streaming replies are debounced into one call with the newest position', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND - 100);
  r.chatEvent({ id: 'a', reply_pos: 6, read_pos: 3 });
  await r.advance(SEND - 100);
  r.chatEvent({ id: 'a', reply_pos: 7, read_pos: 3 });
  await r.advance(SEND - 100);
  assert.deepEqual(r.reads(), [], 'each reply restarted the wait');
  await r.advance(200);
  assert.deepEqual(r.reads(), [7]);
  r.unmount();
});

test('a chat that loses focus before the delay is never marked; the hook cleans up the one it left', async () => {
  const r = rig();
  await r.start();
  r.mount();
  const blur = r.state().focusChat(A);
  await r.advance(SEND - 100);
  blur();
  assert.equal(r.state().visibleChat, undefined, 'blur clears the visible chat');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  assert.equal(r.timers.size, 0, 'no timer is left running for the chat that was left');
  r.unmount();
});

test('switching from one chat to another marks each only while it is focused', async () => {
  const r = rig();
  await r.start();
  r.mount();
  const blurA = r.state().focusChat(A);
  await r.advance(SEND);
  blurA();
  r.state().focusChat(B);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 9]);
  r.unmount();
});

test('a chat is not marked while the app is in the background, and is when it comes back', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND - 100);
  r.state().setForeground(false);
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), [], 'backgrounded before the delay: nothing sent');
  r.state().setForeground(true);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5], 'back on screen: marked once');
  r.unmount();
});

test('a chat is not marked while the app lock covers the screen, and is when it unlocks', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND - 100);
  r.lock.setState({ locked: true });
  assert.equal(r.state().locked, true, 'the lock reaches the store');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), [], 'locked: nothing sent');
  r.lock.setState({ locked: false });
  assert.equal(r.state().locked, false);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

test('a lock that is already showing when the hook starts is respected', async () => {
  const r = rig();
  await r.start();
  r.lock.setState({ locked: true });
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  assert.equal(r.state().locked, true, 'the store knows it is locked');
  r.unmount();
});

test('pop-return: a chat pushed over a chat takes the presence, and popping gives it back to the one underneath', async () => {
  for (const order of ['blur first', 'focus first'] as const) {
    const r = rig();
    await r.start();
    r.mount();
    // A is on screen and has been read.
    const blurA = r.state().focusChat(A);
    await r.advance(SEND);
    assert.deepEqual(r.reads(), [5]);
    // B is pushed over it.
    let blurB!: () => void;
    if (order === 'blur first') { blurA(); blurB = r.state().focusChat(B); } else { blurB = r.state().focusChat(B); blurA(); }
    assert.deepEqual(r.state().visibleChat, B, `${order}: the pushed chat is the visible one (A's blur does not clear B)`);
    await r.advance(SEND);
    assert.deepEqual(r.reads(), [5, 9], `${order}: B is marked`);
    // B is popped; A, underneath, gets focus back. A has a new reply meanwhile.
    r.chatEvent({ id: 'a', reply_pos: 6, read_pos: 5 });
    await r.advance(SEND * 2);
    assert.deepEqual(r.reads(), [5, 9], `${order}: A is not on screen yet, so its new reply is not read`);
    blurB();
    assert.equal(r.state().visibleChat, undefined);
    r.state().focusChat(A);
    assert.deepEqual(r.state().visibleChat, A, `${order}: popping restores the chat underneath`);
    await r.advance(SEND);
    assert.deepEqual(r.reads(), [5, 9, 6], `${order}: A reads its new reply once`);
    r.unmount();
  }
});

test('a settings or other screen over the chat (blur with no chat taking over) stops read marks', async () => {
  const r = rig();
  await r.start();
  r.mount();
  const blur = r.state().focusChat(A);
  await r.advance(SEND - 100);
  blur();
  r.chatEvent({ id: 'a', reply_pos: 8, read_pos: 3 });
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), []);
  const open = r.render(() => r.hooks.useUnreadOf());
  assert.equal(open({ id: 's' }, r.chatOf('a')), true, 'and the chat shows as unread, since nobody is looking at it');
  r.unmount();
});

test('nothing is sent when reply_pos is not above read_pos, or the server sends no marks', async () => {
  const r = rig();
  await r.start([
    { id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 5 },
    { id: 'b', kind: 'chat', title: 'B', reply_pos: 2, read_pos: 7 },
    { id: 'c', kind: 'chat', title: 'C' },
  ]);
  r.mount();
  for (const id of ['a', 'b', 'c']) { const blur = r.state().focusChat({ serverId: 's', chatId: id }); await r.advance(SEND * 2); blur(); }
  assert.deepEqual(r.reads(), []);
  r.unmount();
});

test('previous-chat cleanup: leaving a chat makes it forget what it sent, so reopening it before the server has caught up sends again', async () => {
  const r = rig();
  await r.start();
  r.mount();
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  blur();
  // The server never answered with the new read_pos (the call was lost on the way), so the chat still reads 5 over 3.
  assert.equal(r.chatOf('a').read_pos, 3);
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 5]);
  r.unmount();
});

test('reopening a chat after a reply made while away marks it again, and unmounting stops everything', async () => {
  const r = rig();
  await r.start();
  r.mount();
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  blur();
  r.chatEvent({ id: 'a', reply_pos: 8, read_pos: 5 });
  r.state().focusChat(A);
  await r.advance(SEND - 1);
  r.unmount();
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), [5], 'unmounted before the timer: the second mark is not sent');
  assert.equal(r.timers.size, 0);
});

// ---- the server's marks rule ------------------------------------------------------------------------------------------

// What this runs: the chat is blurred before the server lowers reply_pos and reuses the position, so it shows that the
// store takes those numbers as given, that the chat then shows unread, and that REOPENING it marks again. The chat that
// stays focused through the same lowering is the next section.
test('the server answer replaces the local guess; after a lowered reply_pos and a reused position, a chat that was left shows unread and reopening it marks again', async () => {
  const r = rig();
  await r.start();
  const total = () => r.render(() => r.hooks.useUnreadTotal());
  r.mount();
  await r.advance(0);
  await r.h.tick();
  // Both chats unread: the mute list has loaded (empty), so counts show.
  assert.equal(total(), 2);
  // The server's answer to the mark: read through 5.
  r.answer.read = () => ({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 5 } });
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  assert.equal(r.chatOf('a').read_pos, 5, 'the answer is applied as given');
  blur();
  assert.equal(total(), 1, 'a is read, b is not');
  // The newest reply is deleted: the server lowers reply_pos below the old read_pos. Taken as given, not max()ed.
  r.chatEvent({ id: 'a', reply_pos: 4, read_pos: 4 });
  assert.deepEqual([r.chatOf('a').reply_pos, r.chatOf('a').read_pos], [4, 4]);
  // A new reply reuses row id 5: reply_pos is 5 again but the server put read_pos below it.
  r.chatEvent({ id: 'a', reply_pos: 5, read_pos: 4 });
  assert.deepEqual([r.chatOf('a').reply_pos, r.chatOf('a').read_pos], [5, 4]);
  assert.equal(total(), 2, 'the reused position shows as unread again');
  // Reopening it (a fresh focus, after the blur above) marks 5 again.
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 5]);
  r.unmount();
});

test('a read mark that is in flight reads as read at once, never above reply_pos, and drops when the server answers', async () => {
  const r = rig();
  await r.start();
  r.mount();
  let release!: (v: any) => void;
  r.answer.read = () => new Promise((resolve) => { release = resolve; });
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  blur();
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], 5, 'guess held while the call is out');
  assert.equal(r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf('a')), false, 'a does not show unread');
  // A newer reply arrives from the server meanwhile; the guess is dropped and the server's numbers win.
  r.chatEvent({ id: 'a', reply_pos: 6, read_pos: 3 });
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], undefined);
  assert.equal(r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf('a')), true);
  release({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 5 } });
  await r.h.tick();
  assert.deepEqual([r.chatOf('a').reply_pos, r.chatOf('a').read_pos], [6, 3], 'the older answer does not undo the newer update');
  r.unmount();
});

test('a failed read mark drops the guess so the chat shows unread again', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.answer.read = () => { throw new Error('offline'); };
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  blur();
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], undefined);
  assert.equal(r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf('a')), true);
  r.unmount();
});

// ---- covered by the sidebar drawer ------------------------------------------------------------------------------------

test('a reply that lands while the sidebar drawer covers the open chat stays unread and sends nothing; closing the drawer sends the mark', async () => {
  const r = rig();
  await r.start();
  r.answer.read = (position: number) => ({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: position, read_pos: position } });
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  const unreadA = () => r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf('a'));
  assert.equal(r.state().covered, false, 'not covered to begin with');
  const release = r.state().cover('drawer');                       // AppNavigation: the drawer opened
  r.chatEvent({ id: 'a', reply_pos: 6, read_pos: 5 });
  assert.equal(unreadA(), true, 'the chat is still focused, but the drawer is over it: unread');
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), [5], 'no mark while covered');
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 2, 'a and b both count');
  release();                                                       // the drawer closed
  assert.equal(unreadA(), false, 'on screen again: being read');
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 6]);
  r.unmount();
});

test('a mark that is waiting when the drawer opens is not sent', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND - 100);
  const release = r.state().cover('drawer');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  assert.equal(r.timers.size, 0);
  release();
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

// ---- what was sent, and the server lowering the marks while the chat stays open ---------------------------------------

test('a failed read mark is sent again at the next change, without leaving the chat', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.answer.read = () => { throw new Error('offline'); };
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5], 'tried once');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), [5], 'a failure alone is not retried in a loop');
  r.answer.read = null;                                             // back online
  r.h.store.setState({ toasts: [] });                               // any change in the store
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 5], 'the same position went out again');
  r.unmount();
});

test('a lowered and reused position is marked again while the chat stays focused (no blur in between)', async () => {
  const r = rig();
  await r.start();
  r.answer.read = (position: number) => ({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: position, read_pos: position } });
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  assert.equal(r.chatOf('a').read_pos, 5);
  r.chatEvent({ id: 'a', reply_pos: 4, read_pos: 4 });             // the newest reply was deleted
  r.chatEvent({ id: 'a', reply_pos: 5, read_pos: 4 });             // a new reply took its number
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 5]);
  assert.deepEqual(r.state().visibleChat, A, 'never blurred');
  r.unmount();
});

test('a send that is still out is not repeated by unrelated updates or an older copy of the chat', async () => {
  const r = rig();
  await r.start();
  r.mount();
  let release!: (v: any) => void;
  r.answer.read = () => new Promise((resolve) => { release = resolve; });
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.h.store.setState({ toasts: [] });
  r.chatEvent({ id: 'b', reply_pos: 9, read_pos: 4, title: 'B2' });
  r.chatEvent({ id: 'a', reply_pos: 5, read_pos: 3, title: 'A renamed' });   // a copy from before the mark landed
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), [5], 'the send out there is neither cancelled nor repeated');
  release({});
  await r.h.tick();
  r.chatEvent({ id: 'a', reply_pos: 5, read_pos: 5 });                       // the server confirms
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

test('the server lowers read_pos with reply_pos unchanged (a hand-off answer filled an earlier row): the focused chat marks again, a chat that is not on screen shows unread', async () => {
  const hand = [{ id: 'a', kind: 'chat', title: 'A', reply_pos: 3, read_pos: 0 }];
  const confirm = (position: number) => ({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: position, read_pos: position } });
  for (const answered of [true, false]) {
    // answered: the server's answer to the first mark reached us (a copy with read_pos 3); otherwise no copy ever showed it.
    const r = rig();
    await r.start(hand);
    r.answer.read = answered ? confirm : null;
    r.mount();
    const blur = r.state().focusChat(A);
    await r.advance(SEND);
    assert.deepEqual(r.reads(), [3], `answered=${answered}: first mark`);
    if (answered) assert.equal(r.chatOf('a').read_pos, 3);
    r.chatEvent({ id: 'a', reply_pos: 3, read_pos: 0 });
    await r.advance(SEND);
    assert.deepEqual(r.reads(), [3, 3], `answered=${answered}: focused, so marked again`);
    // Same lowering after the chat is left: nothing is sent and it shows unread.
    r.answer.read = confirm;
    r.chatEvent({ id: 'a', reply_pos: 3, read_pos: 3 });
    blur();
    r.chatEvent({ id: 'a', reply_pos: 3, read_pos: 0 });
    await r.advance(SEND * 3);
    assert.deepEqual(r.reads(), [3, 3], `answered=${answered}: blurred, nothing more is sent`);
    assert.equal(r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf('a')), true, `answered=${answered}: shows unread`);
    assert.equal(r.render(() => r.hooks.useUnreadTotal()), 1);
    r.unmount();
  }
});

test('guard: many store updates while a mark is waiting at the same position send it once, on time', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  // Tokens of a long reply stream in elsewhere: the store changes every 100 ms and this chat is re-checked each time.
  for (let i = 0; i < 7; i++) { await r.advance(100); r.h.store.setState({ toasts: [] }); }
  assert.deepEqual(r.reads(), [], 'not yet: 700 ms');
  await r.advance(100);
  assert.deepEqual(r.reads(), [5], 'sent at 800 ms from the first look, not pushed back by the updates');
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

// ---- the mute list ----------------------------------------------------------------------------------------------------

test('no dot or count shows until the mute list has loaded once; a muted chat never flashes', async () => {
  const r = rig();
  r.answer.prefs = () => ({ prefs: { muted: { a: 0 } } });
  await r.start();
  const total = () => r.render(() => r.hooks.useUnreadTotal());
  const dot = (id: string) => r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf(id));
  assert.equal(total(), 0, 'before the list loads: nothing is counted');
  assert.equal(dot('a'), false);
  assert.equal(dot('b'), false);
  r.mount();
  await r.h.tick();
  assert.equal(r.prefsLoads(), 1);
  assert.equal(dot('a'), false, 'muted: never unread');
  assert.equal(dot('b'), true);
  assert.equal(total(), 1);
  r.unmount();
});

test('a bot with no mute list shows unread without waiting for one', async () => {
  const r = rig();
  await r.start();
  r.h.store.setState((st: any) => ({ runtime: { ...st.runtime, s: { ...st.runtime.s, info: { features: {} } } } }));
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 2);
  r.mount();
  await r.h.tick();
  assert.equal(r.prefsLoads(), 0, 'and it never asks');
  r.unmount();
});

test('a failed mute-list load is retried with a back-off, and the dots appear when it succeeds', async () => {
  const r = rig();
  r.answer.prefs = null;
  await r.start();
  r.mount();
  await r.h.tick();
  assert.equal(r.prefsLoads(), 1);
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 0, 'still nothing shown');
  await r.advance(1999);
  assert.equal(r.prefsLoads(), 1);
  await r.advance(1);
  assert.equal(r.prefsLoads(), 2, 'first retry after 2 s');
  await r.advance(4999);
  assert.equal(r.prefsLoads(), 2);
  await r.advance(1);
  assert.equal(r.prefsLoads(), 3, 'then 5 s');
  r.answer.prefs = () => ({ prefs: { muted: { b: 0 } } });
  await r.advance(15000);
  assert.equal(r.prefsLoads(), 4, 'then 15 s: this one works');
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 1, 'b is muted, a shows');
  await r.advance(120000);
  assert.equal(r.prefsLoads(), 4, 'no more asking once it has loaded');
  r.unmount();
});

test('the mute list is asked for again when the app returns to the foreground, picking up changes made elsewhere', async () => {
  const r = rig();
  await r.start();
  r.mount();
  await r.h.tick();
  assert.equal(r.prefsLoads(), 1);
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 2);
  // Another device mutes b.
  r.answer.prefs = () => ({ prefs: { muted: { b: 0 } } });
  r.state().setForeground(false);
  await r.h.tick();
  assert.equal(r.prefsLoads(), 1, 'going to the background does not ask');
  r.state().setForeground(true);
  await r.h.tick();
  assert.equal(r.prefsLoads(), 2);
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 1);
  r.unmount();
});

test('the mute list is asked for again when the bot reconnects', async () => {
  const r = rig();
  await r.start();
  r.h.store.setState((st: any) => ({ runtime: { ...st.runtime, s: { ...st.runtime.s, status: 'online' } } }));
  r.mount();
  await r.h.tick();
  const before = r.prefsLoads();
  r.h.store.setState((st: any) => ({ runtime: { ...st.runtime, s: { ...st.runtime.s, status: 'offline' } } }));
  await r.h.tick();
  assert.equal(r.prefsLoads(), before, 'dropping does not ask');
  r.answer.prefs = () => ({ prefs: { muted: { a: 0 } } });
  r.h.store.setState((st: any) => ({ runtime: { ...st.runtime, s: { ...st.runtime.s, status: 'online' } } }));
  await r.h.tick();
  assert.equal(r.prefsLoads(), before + 1);
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 1);
  r.unmount();
});

// ---- archived chats ---------------------------------------------------------------------------------------------------

test('chats hidden as archived do not count in the total or show a dot', async () => {
  const r = rig();
  await r.start();
  r.mount();
  await r.h.tick();
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 2);
  r.prefsStore.setState({ prefs: { archivedChats: [JSON.stringify(['s', 'a'])] } });
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 1, 'a is archived');
  const dot = (id: string) => r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf(id));
  assert.equal(dot('a'), false);
  assert.equal(dot('b'), true);
  r.prefsStore.setState({ prefs: { archivedChats: [JSON.stringify(['other', 'a'])] } });
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 2, 'the same chat id on another bot is a different chat');
  r.unmount();
});

// ---- covered by a sheet (the real Sheet.tsx, run by a stand-in for React) ---------------------------------------------

/**
 * One real `Sheet` with its own hook state, wired to the rig's app store through the real `useCover.ts`. The native
 * modules are stood in for: what runs is Sheet's own code, so it is Sheet that has to register the cover.
 * Not run here: a real Modal, the animations, or a device.
 */
function sheetOf(r: ReturnType<typeof rig>) {
  const rt = hookRuntime();
  const gesture: any = new Proxy({}, { get: () => () => gesture });
  const finishing: (() => void)[] = [];                    // animations that have been started and not yet finished
  const animation = (v: any, _c: any, done?: (finished: boolean) => void) => { if (done) finishing.push(() => done(true)); return v; };
  const cover = r.module('useCover.ts', { react: rt.react, './store': { useApp: r.appHook } });
  const exports = rt.load('components/Sheet.tsx', {
    'react-native': { Keyboard: { addListener: () => ({ remove: () => {} }) }, Modal: 'Modal', Platform: { OS: 'android' }, Pressable: 'Pressable', StyleSheet: { absoluteFill: {}, hairlineWidth: 1, create: (x: any) => x }, Text: 'Text', View: 'View', useWindowDimensions: () => ({ width: 400, height: 800 }) },
    'react-native-gesture-handler': { Gesture: { Pan: () => gesture }, GestureDetector: 'GestureDetector', GestureHandlerRootView: 'Root', ScrollView: 'ScrollView' },
    'react-native-reanimated': { default: { View: 'AnimatedView' }, runOnJS: (f: any) => f, useAnimatedStyle: () => ({}), useSharedValue: (value: any) => ({ value }), withSpring: animation, withTiming: animation },
    'react-native-safe-area-context': { useSafeAreaInsets: () => ({ top: 0, bottom: 0 }) },
    '../lib/appLock': { useLock: (select: any) => select({ locked: false }) },
    '../lib/haptics': { haptic: { light: () => {}, selection: () => {} } },
    '../lib/motion': { spring: { soft: {}, snappy: {} }, useReducedMotion: () => false },
    '../lib/themeContext': { makeStyles: () => () => ({}), useTheme: () => ({ colors: { overlay: '#000' } }) },
    '../lib/useCover': cover,
  });
  const show = (visible: boolean) => rt.render(() => exports.Sheet({ visible, onClose: () => {}, title: 'Options', children: null }));
  const open = () => { show(true); };
  /** Asked to close: the leave animation starts, and the sheet is still on screen until it has finished. */
  const closing = () => { show(false); };
  const finish = () => { while (finishing.length) finishing.shift()!(); show(false); };
  const close = () => { closing(); finish(); };
  return { open, closing, finish, close, unmount: rt.unmount };
}

const bothUnread = (r: ReturnType<typeof rig>) => r.render(() => r.hooks.useUnreadOf())({ id: 's' }, r.chatOf('a'));

test('a sheet opened over the chat stops read marks; closing it sends one', async () => {
  const r = rig();
  await r.start();
  r.answer.read = (position: number) => ({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: position, read_pos: position } });
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  const sheet = sheetOf(r);
  sheet.open();
  assert.equal(r.state().covered, true, 'the open sheet covers the chat');
  r.chatEvent({ id: 'a', reply_pos: 6, read_pos: 5 });     // a reply lands while "Chat options" is open
  assert.equal(bothUnread(r), true, 'still unread: the chat is focused but nobody can see it');
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), [5], 'no mark while the sheet is open');
  sheet.close();
  assert.equal(r.state().covered, false);
  assert.equal(bothUnread(r), false, 'on screen again: being read');
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5, 6], 'exactly one mark once it is closed');
  await r.advance(SEND * 5);
  assert.deepEqual(r.reads(), [5, 6]);
  r.unmount();
});

test('a mark that is waiting when a sheet opens is not sent until it closes', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  await r.advance(SEND - 100);
  const sheet = sheetOf(r);
  sheet.open();
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  assert.equal(r.timers.size, 0, 'the waiting mark was cancelled, not just held');
  sheet.close();
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

test('the sheet covers the chat through its leave animation, until it has gone', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  const sheet = sheetOf(r);
  sheet.open();
  sheet.closing();                                          // asked to close: still sliding down over the chat
  assert.equal(r.state().covered, true, 'still drawn over the chat');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  sheet.finish();
  assert.equal(r.state().covered, false);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

test('a drawer and a sheet open together release cleanly: the chat is covered until the last one is gone', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  const drawer = r.state().cover('drawer');
  const sheet = sheetOf(r);
  sheet.open();
  assert.deepEqual({ ...r.state().covers }, { drawer: 1, sheet: 1 });
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  drawer();                                                 // the drawer closes first (a menu row opened the sheet)
  assert.equal(r.state().covered, true, 'the sheet still covers it');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), [], 'no mark while the sheet is open');
  sheet.close();
  assert.equal(r.state().covered, false);
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

test('two stacked sheets: closing the top one leaves the chat covered, closing the last one sends the mark', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  const menu = sheetOf(r), top = sheetOf(r);
  menu.open();
  top.open();                                               // e.g. Chat options -> Branch
  assert.equal(r.state().covers.sheet, 2);
  top.close();
  assert.equal(r.state().covered, true, 'the first sheet is still open');
  await r.advance(SEND * 3);
  assert.deepEqual(r.reads(), []);
  menu.close();
  assert.equal(r.state().covered, false);
  assert.deepEqual({ ...r.state().covers }, {}, 'nothing left behind');
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5]);
  r.unmount();
});

test('a sheet that unmounts while open (navigation, an error) cannot leave the chat covered', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.state().focusChat(A);
  const sheet = sheetOf(r), other = sheetOf(r);
  sheet.open();
  other.open();
  sheet.unmount();                                          // the screen under it went away with the sheet still open
  assert.equal(r.state().covered, true, 'the other sheet still counts');
  sheet.unmount();                                          // a second cleanup must not take the other sheet's cover
  assert.equal(r.state().covers.sheet, 1, 'released once, however often it is called');
  other.unmount();
  assert.equal(r.state().covered, false);
  assert.deepEqual({ ...r.state().covers }, {});
  await r.advance(SEND);
  assert.deepEqual(r.reads(), [5], 'reading goes on');
  r.unmount();
});

test('cover: each holder counts once and releases once; the flag follows the count', async () => {
  const r = rig();
  await r.start();
  const a = r.state().cover('sheet'), b = r.state().cover('sheet'), c = r.state().cover('drawer');
  assert.deepEqual({ ...r.state().covers }, { sheet: 2, drawer: 1 });
  a(); a(); a();
  assert.deepEqual({ ...r.state().covers }, { sheet: 1, drawer: 1 }, 'a release called again does not release another holder');
  assert.equal(r.state().covered, true);
  b(); c();
  assert.deepEqual({ ...r.state().covers }, {});
  assert.equal(r.state().covered, false);
});

test('upsertChat (the branch sheet) keeps the marks a copy of the chat did not carry', async () => {
  const r = rig();
  await r.start();
  r.state().upsertChat('s', { id: 'a', kind: 'chat', title: 'A branched' } as any);
  assert.deepEqual([r.chatOf('a').title, r.chatOf('a').reply_pos, r.chatOf('a').read_pos], ['A branched', 5, 3]);
  r.state().upsertChat('s', { id: 'a', kind: 'chat', title: 'A', reply_pos: 6, read_pos: 6 } as any);
  assert.deepEqual([r.chatOf('a').reply_pos, r.chatOf('a').read_pos], [6, 6], 'marks it does carry are taken as given');
});

test('deleting a chat while its read mark is still in flight leaves no optimistic mark behind', async () => {
  const r = rig();
  await r.start();
  r.mount();
  r.answer.read = () => new Promise(() => {});   // the call never answers
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  blur();
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], 5, 'guess held while the call is out');
  r.h.event({ type: 'chat.delete', chat_id: 'a' });
  await r.h.tick();
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], undefined, 'the deleted chat leaves nothing behind');
  assert.equal(Object.keys(r.state().localRead).length, 0);
});

// ---- a mark sent just before a reconnect ------------------------------------------------------------------------------

test('a mark sent just before a reconnect does not leave the chat looking read when the reconnect shows a lower read_pos', async () => {
  const r = rig();
  await r.start();
  r.mount();
  let answer!: (v: any) => void;
  r.answer.read = () => new Promise((resolve) => { answer = resolve; });   // the socket drops: no answer yet
  const blur = r.state().focusChat(A);
  await r.advance(SEND);
  blur();
  assert.deepEqual(r.reads(), [5]);
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], 5, 'guess held while the call is out');
  assert.equal(bothUnread(r), false, 'looks read on this device meanwhile');
  // The bot is back; the server never got the mark (or a hand-off answer lowered it): hello brings read_pos 3.
  r.h.event({ type: 'hello', chats: [{ id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 3 }, { id: 'b', kind: 'chat', title: 'B', reply_pos: 9, read_pos: 4 }], pending: 0 });
  await r.h.tick();
  assert.equal(r.state().localRead[JSON.stringify(['s', 'a'])], undefined, 'the guess went with the old connection');
  assert.deepEqual([r.chatOf('a').reply_pos, r.chatOf('a').read_pos], [5, 3]);
  assert.equal(bothUnread(r), true, 'the server says unread, so it is unread');
  // The answer to the old call arrives late: it is older than the snapshot and changes nothing.
  answer({ chat: { id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 5 } });
  await r.h.tick();
  assert.deepEqual([r.chatOf('a').reply_pos, r.chatOf('a').read_pos], [5, 3]);
  assert.equal(bothUnread(r), true);
  r.unmount();
});

// ---- the hook file stays portable --------------------------------------------------------------------------------------

/** Every file under src/ that `start` reaches through relative imports, without going into `stop` (and collecting what they import). */
function reach(start: string, stop: string[]) {
  const files = new Set<string>(), packages = new Set<string>(), todo = [start];
  while (todo.length) {
    const file = todo.pop()!;
    if (files.has(file)) continue;
    files.add(file);
    const source = readFileSync(file, 'utf8');
    for (const [, id] of source.matchAll(/(?:from|import)\s+['"]([^'"]+)['"]/g)) {
      if (!id.startsWith('.')) { packages.add(id); continue; }
      const base = normalize(join(dirname(file), id));
      const found = ['.ts', '.tsx', '/index.ts'].map((e) => base + e).find(existsSync);
      if (found && !stop.some((s) => base.endsWith(`/${s}`))) todo.push(found);
    }
  }
  return { files: [...files].map((f) => relative(SRC, f)), packages: [...packages].sort() };
}

test('useUnread.ts and the files it follows use nothing native, and do not import the app lock', () => {
  // This checks the hook's OWN files only. The four gateway modules below (api, pushPrefs, store, prefs) are not walked:
  // they reach react-native, expo-secure-store, expo-crypto, expo/fetch and @noble/*, and nothing here builds or runs
  // the web bundle, so "the web app runs this" is NOT proven by this test. It proves that useUnread.ts, readMark.ts,
  // unread.ts, chatOrganization.ts, types.ts and the one features model file import nothing native and not the lock.
  const gateways = ['api', 'pushPrefs', 'store', 'prefs'];
  const { files, packages } = reach(join(SRC, 'useUnread.ts'), gateways);
  assert.deepEqual([...files].sort(), ['../features/execution/model.ts', 'chatOrganization.ts', 'readMark.ts', 'types.ts', 'unread.ts', 'useUnread.ts']);
  assert.ok(!files.includes('appLock.ts'), 'the lock arrives as an argument');
  assert.deepEqual(packages, ['react'], 'react only');
  for (const file of files) {
    const source = readFileSync(join(SRC, file), 'utf8');
    assert.doesNotMatch(source, /from 'react-native'|from 'expo|AppState|NativeModules|require\(|useLock/, `${file} stays portable`);
  }
  // And what the hook imports directly is exactly this list, so a new native import cannot slip in unnoticed.
  const direct = [...readFileSync(join(SRC, 'useUnread.ts'), 'utf8').matchAll(/from '([^']+)'/g)].map((m) => m[1]).sort();
  assert.deepEqual(direct, ['./api', './chatOrganization', './prefs', './pushPrefs', './readMark', './store', './types', './unread', 'react']);
});

test('the Reports chat has no row in any list, so its restart notices never add to the count or the badge', async () => {
  const r = rig();
  await r.start([
    { id: 'a', kind: 'chat', title: 'A', reply_pos: 5, read_pos: 3 },
    { id: 'home', kind: 'home', title: 'Updates', reply_pos: 18537, read_pos: 0 },
  ]);
  r.mount();
  await r.advance(0);
  await r.h.tick();
  assert.equal(r.render(() => r.hooks.useUnreadTotal()), 1, 'only the chat that has a row counts');
  assert.equal(r.render(() => r.hooks.useUnreadOf())(r.state().servers[0], r.chatOf('home')), false);
  r.unmount();
});
