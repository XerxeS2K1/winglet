import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';
import { createStore } from 'zustand/vanilla';

export class ApiError extends Error {
  status: number;
  data?: any;
  constructor(message: string, status: number, data?: any) { super(message); this.status = status; this.data = data; }
}

// Exercise the real store and helper with only transport/storage replaced. Expo native imports
// cannot run under node:test; compiling the production modules keeps the state transitions intact.
export function harness(os = 'web') {
  let request: (...args: any[]) => Promise<any> = async () => ({ items: [], pending: 0 });
  let socket: any;
  let recoveryRequest = async (_: any): Promise<any> => null;
  const timers: (() => void)[] = [];
  const played: string[] = [];
  const phoneCalls: string[] = [];
  const sockets: string[] = [];
  const cache = new Map<string, any>();
  let persisted: any;
  class FakeSocket {
    readyState = 1;
    sent: any[] = [];
    onmessage?: (event: any) => void;
    onclose?: (event: any) => void;
    constructor(url: string) { socket = this; sockets.push(url); }
    send(data: string) { this.sent.push(JSON.parse(data)); }
    close() {}
    event(data: any) { this.onmessage?.({ data: JSON.stringify(data) }); }
  }
  // Stands in for the ntfy subscription: "finding" an address returns whatever the test says.
  class FakeCoordinator {
    members = new Map<string, any>();
    join(id: string, m: any) { this.members.set(id, m); }
    leave(id: string) { this.members.delete(id); }
    async want(id: string) {
      const m = this.members.get(id);
      const updated = m && await recoveryRequest(m.server());
      if (!updated || this.members.get(id) !== m) return;
      recoveryRequest = async () => null; // each announcement is used once (its revision is now current)
      await m.recovered(updated);
    }
    satisfied() {}
    setForeground() {}
    setOnline() {}
    retryNow() {}
  }
  function compile(file: string, imports: Record<string, any>) {
    const exports: any = {};
    const source = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
    vm.runInNewContext(source, {
      exports, require: (id: string) => {
        if (id in imports) return imports[id];
        throw new Error(`Unexpected import ${id}`);
      },
      WebSocket: FakeSocket, setTimeout: (fn: () => void) => { timers.push(fn); return 0; }, clearTimeout: () => {},
      setInterval: () => 0, clearInterval: () => {},
    });
    return exports;
  }
  const helpers = compile('../../src/lib/messages.ts', {});
  // The frame timer of streamed updates is driven by hand (`frame()`), apart from the reconnect timers in `timers`.
  const frames: Array<{ fn: () => void; ms: number; live: boolean }> = [];
  const streamModule = compile('../../src/lib/streamBuffer.ts', {});
  const streamBuffer = { ...streamModule, createStreamBuffer: (apply: any) => streamModule.createStreamBuffer(apply, {
    set: (fn: () => void, ms: number) => { frames.push({ fn, ms, live: true }); return frames.length - 1; },
    clear: (id: number) => { if (frames[id]) frames[id].live = false; },
  }) };
  const handled = compile('../../src/lib/handledNotifications.ts', {});
  const cleared: any[] = [];
  const perfCalls: any[] = [];
  const perfState = { on: true };
  const taskModel = compile('../../src/features/execution/model.ts', {});
  const replayProtocol = compile('../../src/features/event-replay/protocol.ts', {});
  const replaySession = compile('../../src/features/event-replay/session.ts', { './protocol': replayProtocol });
  const replayMerge = compile('../../src/features/event-replay/merge.ts', {});
  const replayCheckpoint = compile('../../src/features/event-replay/checkpoint.ts', {});
  const projectHelpers = compile('../../src/features/projects/logic.ts', {});
  const authCheck = compile('../../src/lib/authCheck.ts', {});
  const { useApp: store } = compile('../../src/lib/store.ts', {
    zustand: { create: (fn: any) => createStore(fn) },
    'zustand/react/shallow': { useShallow: (fn: any) => fn },
    'react-native': { Platform: { OS: os } },
    './recovery': { RecoveryCoordinator: FakeCoordinator },
    '../features/phone-tools/runtime': { phoneHello: () => phoneCalls.push('hello'), phoneEvent: () => phoneCalls.push('event'), phoneDisconnect: () => phoneCalls.push('disconnect'), phoneVisibility: () => phoneCalls.push('visibility') },
    './messages': helpers,
    './streamBuffer': streamBuffer,
    './commands': { needsSignature: (text: string) => /^\/(?:approve|yolo|approvals)(?:@[^\s]+)?(?:\s|$)/i.test(text.trim()) },
    '../features/projects/logic': projectHelpers,
    '../features/event-replay/session': replaySession,
    '../features/event-replay/merge': replayMerge,
    '../features/event-replay/checkpoint': replayCheckpoint,
    './api': { api: (...args: any[]) => request(...args), ApiError, wsUrl: (s: any) => s.url,
      signedApi: (server: any, method: string, path: string, data?: unknown) =>
        request(server, path, { method, body: data === undefined ? undefined : JSON.stringify(data) }) },
    './cache': {
      cacheGet: async (key: string, fallback: any) => (cache.has(key) ? structuredClone(cache.get(key)) : fallback),
      cacheSetStrict: async (key: string, value: any) => { cache.set(key, structuredClone(value)); },
      cacheSet: async (key: string, value: any) => { cache.set(key, structuredClone(value)); },
      cacheRemove: async (prefix: string) => { for (const k of [...cache.keys()]) if (k.startsWith(prefix)) cache.delete(k); },
      cacheDeleteStrict: async (key: string) => { cache.delete(key); },
      cacheKeys: async (prefix: string) => [...cache.keys()].filter((k) => k.startsWith(prefix)),
    },
    './verify': { NEEDS_VERIFY: 'Verify this phone to do that.' },
    './network': { refreshNetworkNow: async () => {} },
    // Same logic, but no real waiting between the re-checks.
    './authCheck': { ...authCheck, AUTH_RECHECK_DELAYS_MS: [1, 1], pause: async () => {} },
    './handledNotifications': handled,
    './unread': compile('../../src/lib/unread.ts', {}),
    './perf': { get PERF_ON() { return perfState.on; }, perfMessageSent: (chat: string) => perfCalls.push(['sent', chat]), perfMessageUpdate: (chat: string, m: any, replayed?: boolean) => perfCalls.push(['update', chat, m, !!replayed]),
      perfSaveStart: () => 0, perfSaveDone: () => {},
      perfSendStage: (clientId: string, stage: string, f?: any) => perfCalls.push(['stage', stage, f ?? {}, clientId]), perfSendEcho: (clientId: string) => perfCalls.push(['echo', clientId]) },
    '../features/encrypted-push/native': { pushNative: { clear: (server: string, device: string, tags: string[]) => cleared.push([server, device, ...tags]) } },
    '../features/execution/model': taskModel,
    './sounds': { sound: { reply: () => played.push('reply'), needsYou: () => played.push('needsYou'), tap: () => {}, sent: () => {} } },
    './storage': { getJSON: async (key: string, fallback: any) => (key === 'winglet.servers' && persisted) || fallback,
      setJSON: async (key: string, value: any) => { if (key === 'winglet.servers') persisted = value; } },
  });
  const tick = () => new Promise(resolve => setImmediate(resolve));
  return {
    store, cache, played, phoneCalls, cleared, perfCalls, perfState, taskModel, setRequest: (fn: typeof request) => { request = fn; },
    setRecovery: (fn: typeof recoveryRequest) => { recoveryRequest = fn; },
    disconnect: () => { socket.readyState = 3; socket.onclose?.({ code: 1006 }); },
    /** The end of the streaming frame: whatever waited is applied. */
    frame: () => { const f = frames.find((x) => x.live); if (f) { f.live = false; f.fn(); } return !!f; }, frames,
    retry: () => timers.shift()?.(), timers, sockets, persisted: () => persisted, socket: () => socket, tick,
    event: (data: any) => socket.event(data),
    hello: async () => { socket.event({ type: 'hello', chats: [{ id: 'general', kind: 'chat', title: 'General' }], pending: 0 }); await tick(); },
    async connect() {
      await store.getState().addServer({ id: 's', url: 'http://test', token: 'test', deviceId: 'dev', bot: { title: 'Test' },
        ...(os === 'android' ? { recovery: { server: 'https://ntfy.sh', topic: 'private', key: 'secret', revision: 1 } } : {}) });
      store.getState().setVisibleChat({ serverId: 's', chatId: 'general' });
    },
    messages: () => store.getState().runtime.s.messages.general ?? [],
    outbox: () => store.getState().runtime.s.outbox,
  };
}
