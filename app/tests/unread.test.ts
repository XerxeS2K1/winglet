import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { test } from 'node:test';
import ts from 'typescript';

function compile(file: string, imports: Record<string, any> = {}) {
  const exports: any = {};
  vm.runInNewContext(ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText,
  { exports, require: (id: string) => { if (id in imports) return imports[id]; throw new Error(`Unexpected import ${id}`); } });
  return exports;
}
const unread = compile('../src/lib/unread.ts');
const { isUnread, unreadCount, isMuted, mergeChat, readTarget, unreadShown, withLocalRead, chatUnread, muteListKnown, onScreen } = unread;
const { createReadMarker, READ_MARK_DELAY_MS } = compile('../src/lib/readMark.ts', { './unread': unread });

const chat = (id: string, reply_pos?: number, read_pos?: number) => ({ id, kind: 'chat', title: id, ...(reply_pos === undefined ? {} : { reply_pos }), ...(read_pos === undefined ? {} : { read_pos }) });

test('a chat is unread when the newest reply is past the read mark', () => {
  assert.equal(isUnread(chat('a', 5, 3), false), true);
  assert.equal(isUnread(chat('a', 1, 0), false), true);
});

test('equal marks, or a read mark ahead, are read', () => {
  assert.equal(isUnread(chat('a', 5, 5), false), false);
  assert.equal(isUnread(chat('a', 3, 5), false), false);
  assert.equal(isUnread(chat('a', 0, 0), false), false);
});

test('a server without the feature sends no fields, so nothing is unread', () => {
  assert.equal(isUnread(chat('a'), false), false);
  assert.equal(isUnread(chat('a', 5), false), false);
  assert.equal(isUnread(chat('a', undefined, 0), false), false);
  assert.equal(isUnread(undefined, false), false);
  assert.equal(isUnread({ reply_pos: null, read_pos: 0 } as any, false), false);
  assert.equal(isUnread({ reply_pos: NaN, read_pos: 0 } as any, false), false);
});

test('a muted chat is never unread', () => {
  assert.equal(isUnread(chat('a', 5, 3), true), false);
});

test('unreadCount counts unread chats and honours the mute test', () => {
  const chats = [chat('a', 5, 3), chat('b', 2, 2), chat('c', 9, 1), chat('d'), chat('e', 4, 0)];
  assert.equal(unreadCount(chats), 3);
  assert.equal(unreadCount(chats, (c: any) => c.id === 'c'), 2);
  assert.equal(unreadCount([]), 0);
  assert.equal(unreadCount(new Set([chat('a', 2, 1)])), 1, 'any iterable works');
});

test('mute lookup: this chat or all chats, timed or until turned back on', () => {
  assert.equal(isMuted(undefined, 'a', 100), false);
  assert.equal(isMuted({ a: 200 }, 'a', 100), true);
  assert.equal(isMuted({ a: 50 }, 'a', 100), false, 'an expired mute no longer counts');
  assert.equal(isMuted({ a: 0 }, 'a', 100), true, '0 means until turned back on');
  assert.equal(isMuted({ '*': 0 }, 'b', 100), true);
  assert.equal(isMuted({ a: 200 }, 'b', 100), false);
});

test('chat.update merge takes the server marks as given, including lower ones', () => {
  const before = chat('a', 5, 3);
  assert.deepEqual({ ...mergeChat(before, { ...chat('a', 7, 3), title: 'New' }) }, { ...chat('a', 7, 3), title: 'New' }, 'newer marks are taken');
  assert.deepEqual({ ...mergeChat(before, { ...chat('a'), title: 'Renamed' }) }, { ...chat('a', 5, 3), title: 'Renamed' }, 'an update that carries no marks keeps them');
  assert.deepEqual({ ...mergeChat(before, chat('a', 5, 5)) }, chat('a', 5, 5), 'a read mark that caught up is taken');
  assert.deepEqual({ ...mergeChat(undefined, chat('a', 1, 0)) }, chat('a', 1, 0));
  const same = chat('a', 5, 3);
  assert.equal(mergeChat(before, same), same, 'nothing to fix: the incoming object is kept as is');
});

test('the server may lower reply_pos: deleting the newest reply puts it back on the earlier one', () => {
  const before = chat('a', 9, 9);
  assert.deepEqual({ ...mergeChat(before, chat('a', 6, 6)) }, chat('a', 6, 6), 'both marks go down');
  assert.deepEqual({ ...mergeChat(chat('a', 9, 4), chat('a', 6, 4)) }, chat('a', 6, 4), 'reply_pos alone goes down');
});

test('a new reply that reuses a deleted reply position is unread: the server set read_pos below it', () => {
  // Read through 5, then reply 5 is deleted (reply_pos 4) and a new reply takes row id 5.
  const reused = mergeChat(mergeChat(chat('a', 5, 5), chat('a', 4, 4)), chat('a', 5, 4));
  assert.deepEqual({ ...reused }, chat('a', 5, 4));
  assert.equal(isUnread(reused, false), true, 'with max() it would read 5 and 5, and the new reply would be lost');
  assert.equal(readTarget({ foreground: true, visibleChat: { serverId: 's', chatId: 'a' } }, 's', reused), 5);
});

test('an optimistic read mark is held only up to reply_pos and never below the server read_pos', () => {
  assert.deepEqual({ ...withLocalRead(chat('a', 5, 3), 5) }, chat('a', 5, 5));
  assert.deepEqual({ ...withLocalRead(chat('a', 5, 3), 99) }, chat('a', 5, 5), 'never above reply_pos');
  assert.deepEqual({ ...withLocalRead(chat('a', 5, 4), 2) }, chat('a', 5, 4), 'never below read_pos');
  const plain = chat('a', 5, 3);
  assert.equal(withLocalRead(plain, undefined), plain);
  assert.equal(withLocalRead(chat('a'), 5).read_pos, undefined, 'a server without marks stays without');
});

test('chatUnread: one rule for the dot, the title and the counts', () => {
  const off = { foreground: true, locked: false };
  const input = (over: any = {}) => ({ presence: off, serverId: 's', chat: chat('a', 5, 3), muted: {}, muteKnown: true, ...over });
  assert.equal(chatUnread(input()), true);
  assert.equal(chatUnread(input({ muteKnown: false })), false, 'before the mute list has loaded nothing shows');
  assert.equal(chatUnread(input({ muted: { a: 0 } })), false, 'muted');
  assert.equal(chatUnread(input({ archived: true })), false, 'archived');
  assert.equal(chatUnread(input({ local: 5 })), false, 'read here, the answer is on its way');
  assert.equal(chatUnread(input({ presence: { foreground: true, visibleChat: { serverId: 's', chatId: 'a' } } })), false, 'on screen');
  assert.equal(chatUnread(input({ presence: { foreground: true, locked: true, visibleChat: { serverId: 's', chatId: 'a' } } })), true, 'behind the lock it is not being read');
  assert.equal(muteListKnown(false, undefined), false, 'bot info not here yet');
  assert.equal(muteListKnown(false, { features: {} }), true, 'a bot without a mute list has nothing to wait for');
  assert.equal(muteListKnown(false, { features: { mute: true } }), false);
  assert.equal(muteListKnown(true, { features: { mute: true } }), true);
});

const here = { serverId: 's', chatId: 'a' };
test('read target: the app in the background marks nothing', () => {
  assert.equal(readTarget({ foreground: false, visibleChat: here }, 's', chat('a', 5, 3)), null);
});
test('read target: another chat open marks nothing', () => {
  assert.equal(readTarget({ foreground: true, visibleChat: { serverId: 's', chatId: 'b' } }, 's', chat('a', 5, 3)), null);
  assert.equal(readTarget({ foreground: true, visibleChat: { serverId: 'other', chatId: 'a' } }, 's', chat('a', 5, 3)), null, 'same chat id on another bot');
});
test('read target: no chat screen visible marks nothing', () => {
  assert.equal(readTarget({ foreground: true }, 's', chat('a', 5, 3)), null);
});
test('read target: the app lock covering the screen marks nothing, and unlocking marks again', () => {
  assert.equal(readTarget({ foreground: true, locked: true, visibleChat: here }, 's', chat('a', 5, 3)), null);
  assert.equal(readTarget({ foreground: true, locked: false, visibleChat: here }, 's', chat('a', 5, 3)), 5);
  assert.equal(onScreen({ foreground: true, locked: true, visibleChat: here }, 's', 'a'), false);
});
test('read target: the open, visible chat in the foreground marks its newest reply', () => {
  assert.equal(readTarget({ foreground: true, visibleChat: here }, 's', chat('a', 5, 3)), 5);
});
test('read target: a reply arriving while open is the next target', () => {
  const presence = { foreground: true, visibleChat: here };
  assert.equal(readTarget(presence, 's', chat('a', 5, 5)), null);
  assert.equal(readTarget(presence, 's', chat('a', 6, 5)), 6);
});
test('read target: never a position that is not above read_pos, nor without the fields', () => {
  const presence = { foreground: true, visibleChat: here };
  assert.equal(readTarget(presence, 's', chat('a', 3, 5)), null);
  assert.equal(readTarget(presence, 's', chat('a', 5, 5)), null);
  assert.equal(readTarget(presence, 's', chat('a', 0, 0)), null);
  assert.equal(readTarget(presence, 's', chat('a')), null, 'old server: no call is made');
  assert.equal(readTarget(presence, 's', chat('a', 5)), null);
  assert.equal(readTarget(presence, 's', undefined), null);
});

test('the chat on screen does not flash as unread, a background chat does', () => {
  const open = { foreground: true, visibleChat: here };
  assert.equal(unreadShown(open, 's', chat('a', 5, 3), false), false);
  assert.equal(unreadShown(open, 's', chat('b', 5, 3), false), true);
  assert.equal(unreadShown({ foreground: false, visibleChat: here }, 's', chat('a', 5, 3), false), true, 'app in background: it is still unread');
  assert.equal(unreadShown(open, 's', chat('b', 5, 3), true), false, 'muted');
});

/** A marker with a fake clock and a recorded outbox. */
function marker(state: { presence: any; chat: any }, send: (s: string, c: string, p: number) => Promise<any> = async () => ({})) {
  const timers = new Map<number, { fn: () => void; at: number }>();
  let id = 0, now = 0;
  const calls: Array<[string, string, number]> = [];
  const m = createReadMarker({
    send: (s: string, c: string, p: number) => { calls.push([s, c, p]); return send(s, c, p); },
    current: () => state,
    setTimer: (fn: () => void, ms: number) => { timers.set(++id, { fn, at: now + ms }); return id; },
    clearTimer: (h: number) => { timers.delete(h); },
  });
  const advance = async (ms: number) => {
    now += ms;
    for (const [h, t] of [...timers]) if (t.at <= now) { timers.delete(h); t.fn(); }
    await new Promise((r) => setImmediate(r));
  };
  return { m, calls, advance, timers };
}

test('debounce: a burst of streamed replies sends one call with the latest position', async () => {
  const state = { presence: { foreground: true, visibleChat: here }, chat: chat('a', 1, 0) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a');
  for (let n = 2; n <= 40; n++) { state.chat = chat('a', n, 0); m.update('s', 'a'); await advance(20); }
  assert.equal(calls.length, 0, 'still inside the delay: nothing sent while it streams');
  await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls, [['s', 'a', 40]]);
  assert.equal(READ_MARK_DELAY_MS, 800);
});

test('opening a chat sends once, and the same position is not sent again', async () => {
  const state = { presence: { foreground: true, visibleChat: here }, chat: chat('a', 5, 3) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a'); m.update('s', 'a'); m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS);
  m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS * 2);
  assert.deepEqual(calls, [['s', 'a', 5]]);
  // the server answers with the new read_pos: still nothing to send
  state.chat = chat('a', 5, 5); m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS * 2);
  assert.equal(calls.length, 1);
});

test('a reply that arrives while the chat stays open is sent as a second call', async () => {
  const state = { presence: { foreground: true, visibleChat: here }, chat: chat('a', 5, 3) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  state.chat = chat('a', 5, 5); m.update('s', 'a');
  state.chat = chat('a', 8, 5); m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls, [['s', 'a', 5], ['s', 'a', 8]]);
});

test('nothing is sent from the background, or after the chat was left before the timer fired', async () => {
  const state: any = { presence: { foreground: false, visibleChat: here }, chat: chat('a', 5, 3) };
  const { m, calls, advance, timers } = marker(state);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS * 2);
  assert.equal(calls.length, 0);
  assert.equal(timers.size, 0, 'no timer is even started');
  state.presence = { foreground: true, visibleChat: here }; m.update('s', 'a');
  state.presence = { foreground: true, visibleChat: { serverId: 's', chatId: 'b' } }; m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS * 2);
  assert.equal(calls.length, 0, 'left before the delay ran out');
});

test('the app going to the background cancels a waiting mark; coming back marks again', async () => {
  const state: any = { presence: { foreground: true, visibleChat: here }, chat: chat('a', 5, 3) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a');
  state.presence = { foreground: false, visibleChat: here }; m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS * 2);
  assert.equal(calls.length, 0);
  state.presence = { foreground: true, visibleChat: here }; m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls, [['s', 'a', 5]]);
});

test('a failed call is ignored quietly, whether it rejects or throws', async () => {
  const state = { presence: { foreground: true, visibleChat: here }, chat: chat('a', 5, 3) };
  const rejecting = marker(state, async () => { throw new Error('offline'); });
  rejecting.m.update('s', 'a');
  await rejecting.advance(READ_MARK_DELAY_MS);
  assert.equal(rejecting.calls.length, 1);
  const throwing = marker(state, (() => { throw new Error('sync'); }) as any);
  throwing.m.update('s', 'a');
  await throwing.advance(READ_MARK_DELAY_MS);
  assert.equal(throwing.calls.length, 1);
});

test('a server without the feature never gets a call', async () => {
  const state = { presence: { foreground: true, visibleChat: here }, chat: chat('a') };
  const { m, calls, advance, timers } = marker(state);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS * 3);
  assert.equal(calls.length, 0); assert.equal(timers.size, 0);
});

// ---- covered by the sidebar drawer ------------------------------------------------------------------------------------

test('a chat covered by the sidebar drawer is not on screen: nothing is marked and it still shows unread', () => {
  const open = { foreground: true, visibleChat: here };
  const covered = { ...open, covered: true };
  assert.equal(onScreen(open, 's', 'a'), true);
  assert.equal(onScreen({ ...open, covered: false }, 's', 'a'), true, 'an uncovered chat is on screen');
  assert.equal(onScreen(covered, 's', 'a'), false);
  assert.equal(readTarget(covered, 's', chat('a', 5, 3)), null);
  assert.equal(readTarget({ ...open, covered: false }, 's', chat('a', 5, 3)), 5);
  assert.equal(unreadShown(covered, 's', chat('a', 5, 3), false), true, 'the reply behind the drawer shows as unread');
});

test('the drawer opening cancels a waiting mark, and closing it sends the mark', async () => {
  const state: any = { presence: { foreground: true, visibleChat: here }, chat: chat('a', 5, 3) };
  const { m, calls, advance, timers } = marker(state);
  m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS - 100);
  state.presence = { foreground: true, covered: true, visibleChat: here }; m.update('s', 'a');
  assert.equal(timers.size, 0, 'the waiting mark is cancelled');
  state.chat = chat('a', 6, 3); m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS * 3);
  assert.equal(calls.length, 0, 'a reply landing behind the drawer is not marked');
  state.presence = { foreground: true, covered: false, visibleChat: here }; m.update('s', 'a');
  await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls, [['s', 'a', 6]]);
});

// ---- the position that was sent -----------------------------------------------------------------------------------------

/** A send whose answer the test controls. */
function gate() {
  const waiting: Array<{ ok: () => void; fail: () => void }> = [];
  const send = () => new Promise<any>((resolve, reject) => { waiting.push({ ok: () => resolve({}), fail: () => reject(new Error('offline')) }); });
  return { send, waiting };
}
const looking = () => ({ foreground: true, visibleChat: here });

test('a failed send does not stand in for a sent one: the next look retries the same position', async () => {
  for (const how of ['rejects', 'throws'] as const) {
    const state: any = { presence: looking(), chat: chat('a', 5, 3) };
    let failing = true;
    const { m, calls, advance } = marker(state, ((s: string, c: string, p: number) => {
      if (!failing) return Promise.resolve({});
      if (how === 'throws') throw new Error('sync');
      return Promise.reject(new Error('offline'));
    }) as any);
    m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
    assert.equal(calls.length, 1, how);
    failing = false;
    m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
    assert.deepEqual(calls, [['s', 'a', 5], ['s', 'a', 5]], `${how}: sent again`);
    m.update('s', 'a'); await advance(READ_MARK_DELAY_MS * 2);
    assert.equal(calls.length, 2, `${how}: and once it worked, not a third time`);
  }
});

test('a failure of an older send does not erase a newer position that is already out', async () => {
  const state: any = { presence: looking(), chat: chat('a', 5, 3) };
  const g = gate();
  const { m, calls, advance } = marker(state, g.send);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  state.chat = chat('a', 6, 3); m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls.map((c) => c[2]), [5, 6]);
  g.waiting[0].fail(); await advance(0);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS * 2);
  assert.deepEqual(calls.map((c) => c[2]), [5, 6], '6 is still out; the failure of 5 does not make it go again');
});

test('a reused position is sent again while the chat stays open: the server confirmed, then lowered and reused it', async () => {
  const state: any = { presence: looking(), chat: chat('a', 5, 3) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  state.chat = chat('a', 5, 5); m.update('s', 'a');           // the server took the mark
  state.chat = chat('a', 4, 4); m.update('s', 'a');           // the newest reply was deleted
  state.chat = chat('a', 5, 4); m.update('s', 'a');           // a new reply reused its number
  await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls.map((c) => c[2]), [5, 5]);
});

test('a copy that lowers read_pos below what was sent, with reply_pos unchanged, sends the mark again while the chat is open', async () => {
  // A hand-off answer filled an earlier row: the server put read_pos back to just before it; reply_pos did not move.
  const state: any = { presence: looking(), chat: chat('a', 3, 3) };
  const { m, calls, advance } = marker(state);
  state.chat = chat('a', 3, 0); m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls.map((c) => c[2]), [3], 'the first mark');
  // The answer to it never reached us, so no copy ever showed read_pos 3. Then the server lowers read_pos.
  state.chat = chat('a', 3, 0); m.update('s', 'a'); await advance(READ_MARK_DELAY_MS * 2);
  assert.deepEqual(calls.map((c) => c[2]), [3, 3], 'marked again');
});

test('the same copy of the chat, seen again and again, does not send the mark again and again', async () => {
  // The answer to the mark may never come (or carry no chat); every store change re-checks the chat, but it is the same copy.
  const state: any = { presence: looking(), chat: chat('a', 3, 0) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  for (let i = 0; i < 20; i++) { m.update('s', 'a'); await advance(READ_MARK_DELAY_MS); }
  assert.deepEqual(calls.map((c) => c[2]), [3]);
});

test('the same lowering while the chat is not on screen shows it unread and sends nothing', async () => {
  const state: any = { presence: looking(), chat: chat('a', 3, 0) };
  const { m, calls, advance } = marker(state);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  state.chat = chat('a', 3, 3); m.update('s', 'a');           // read
  const away = { foreground: true, visibleChat: { serverId: 's', chatId: 'other' } };
  state.presence = away; m.update('s', 'a');
  state.chat = chat('a', 3, 0); m.update('s', 'a');           // lowered, reply_pos unchanged
  await advance(READ_MARK_DELAY_MS * 3);
  assert.deepEqual(calls.map((c) => c[2]), [3], 'nothing sent for a chat nobody is looking at');
  assert.equal(unreadShown(away, 's', state.chat, false), true);
});

test('a send that is still out is not repeated by an unrelated update, nor by an older copy of the chat', async () => {
  const state: any = { presence: looking(), chat: chat('a', 5, 3) };
  const g = gate();
  const { m, calls, advance } = marker(state, g.send);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  assert.equal(calls.length, 1);
  for (let i = 0; i < 5; i++) { m.update('s', 'a'); await advance(READ_MARK_DELAY_MS); }   // unrelated store changes
  state.chat = { ...chat('a', 5, 3), title: 'renamed' }; m.update('s', 'a');              // a copy from before the mark landed
  await advance(READ_MARK_DELAY_MS * 3);
  assert.equal(calls.length, 1, 'still the one send');
  g.waiting[0].ok(); await advance(0);
  state.chat = chat('a', 5, 5); m.update('s', 'a'); await advance(READ_MARK_DELAY_MS * 2);
  assert.equal(calls.length, 1);
});

test('a copy that confirms the mark and then lowers it while the first answer is still out sends again', async () => {
  const state: any = { presence: looking(), chat: chat('a', 5, 3) };
  const g = gate();
  const { m, calls, advance } = marker(state, g.send);
  m.update('s', 'a'); await advance(READ_MARK_DELAY_MS);
  state.chat = chat('a', 5, 5); m.update('s', 'a');           // a chat.update says the server has it
  state.chat = chat('a', 5, 3); m.update('s', 'a');           // then something lowered read_pos, the first answer still on its way
  await advance(READ_MARK_DELAY_MS);
  assert.deepEqual(calls.map((c) => c[2]), [5, 5]);
});

test('guard: a burst of updates at the same position with a mark waiting fires one send, and does not push it later', async () => {
  const state: any = { presence: looking(), chat: chat('a', 5, 3) };
  const { m, calls, advance, timers } = marker(state);
  m.update('s', 'a');
  // A long streaming reply elsewhere changes the store dozens of times; each change re-checks this chat at the same position.
  for (let i = 0; i < 70; i++) { await advance(10); m.update('s', 'a'); assert.equal(timers.size, 1, 'one timer, never re-armed'); }
  assert.equal(calls.length, 0);
  await advance(100);   // 700 + 100 = the first timer's 800 ms
  assert.deepEqual(calls.map((c) => c[2]), [5], 'sent on time, once');
  await advance(READ_MARK_DELAY_MS * 2);
  assert.equal(calls.length, 1);
});
