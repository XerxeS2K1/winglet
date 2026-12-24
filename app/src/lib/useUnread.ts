import { useCallback, useEffect } from 'react';
import { api } from './api';
import { chatKey } from './chatOrganization';
import { usePrefs } from './prefs';
import { createReadMarker } from './readMark';
import { pushPrefsKey, usePushPrefs, type PushPrefs } from './pushPrefs';
import { useApp } from './store';
import type { Chat, Server } from './types';
import { chatUnread, localKey, muteListKnown, type Presence } from './unread';

/**
 * Shared by the phone and the web app: only the stores, fetch and timers are used, nothing native. The app lock's
 * state arrives through `useReadMarks(lock)` so this file never imports the lock itself.
 */

type Keyed = Pick<Server, 'id' | 'parent'>;

/** What the unread rule reads from the app store. */
type Snapshot = Pick<ReturnType<typeof useApp.getState>, 'foreground' | 'locked' | 'covered' | 'visibleChat' | 'localRead' | 'runtime'>;

const presenceOf = (s: Pick<Snapshot, 'foreground' | 'locked' | 'covered' | 'visibleChat'>): Presence => ({ foreground: s.foreground, locked: s.locked, covered: s.covered, visibleChat: s.visibleChat });

/** The one place the dot, the bold title, the count and the menu total are decided. */
function shown(s: Snapshot, prefs: Record<string, PushPrefs>, archived: ReadonlySet<string>, server: Keyed, chat: Chat): boolean {
  // Only a chat that has a row in the lists can show a dot or be cleared. The Reports chat (restart notices) has none.
  if (chat.kind !== 'chat') return false;
  const key = pushPrefsKey(server);
  return chatUnread({
    presence: presenceOf(s), serverId: server.id, chat,
    muted: prefs[key]?.muted,
    // Until this device's mute list has loaded once, a muted chat would flash as unread: show nothing instead.
    muteKnown: muteListKnown(prefs[key] !== undefined, s.runtime[server.id]?.info),
    local: s.localRead[localKey(server.id, chat.id)],
    archived: archived.has(chatKey(server.id, chat.id)),
  });
}

const archivedSet = (archivedChats: string[]) => new Set(archivedChats);

/** Whether a chat should show as unread: a reply past the shared read mark, not muted here, not archived here, not on screen. */
export function useUnreadOf() {
  const prefs = usePushPrefs((st) => st.byServer);
  const archivedChats = usePrefs((st) => st.prefs.archivedChats);
  const foreground = useApp((s) => s.foreground);
  const locked = useApp((s) => s.locked);
  const covered = useApp((s) => s.covered);
  const visibleChat = useApp((s) => s.visibleChat);
  const localRead = useApp((s) => s.localRead);
  // Which bots have a mute list or not changes rarely; a string keeps rows from redrawing on every streamed token.
  const known = useApp((s) => s.servers.map((x) => `${x.id}:${s.runtime[x.id]?.info?.features?.mute ? 1 : s.runtime[x.id]?.info ? 0 : '?'}`).join('|'));
  return useCallback((server: Keyed, chat: Chat) => {
    const s = useApp.getState();
    return shown({ foreground, locked, covered, visibleChat, localRead, runtime: s.runtime }, prefs, archivedSet(archivedChats), server, chat);
  }, [prefs, archivedChats, foreground, locked, covered, visibleChat, localRead, known]);
}

/** How many chats, across every bot on this phone, show as unread. Archived chats do not count. */
export function useUnreadTotal(): number {
  const prefs = usePushPrefs((st) => st.byServer);
  const archivedChats = usePrefs((st) => st.prefs.archivedChats);
  return useApp(useCallback((s) => {
    const archived = archivedSet(archivedChats);
    let n = 0;
    for (const server of s.servers) {
      for (const chat of Object.values(s.runtime[server.id]?.chats ?? {})) if (shown(s, prefs, archived, server, chat)) n++;
    }
    return n;
  }, [prefs, archivedChats]));
}

/** How long to wait before asking again for a mute list that did not load: 2 s, then longer, up to a minute. */
export const MUTE_RETRY_MS = [2000, 5000, 15000, 30000, 60000];

/** What `useReadMarks` needs of the app lock (the real one is a zustand store). */
export type LockSource = { getState: () => { locked: boolean }; subscribe: (listener: (state: { locked: boolean }) => void) => () => void };

/**
 * Mounted once. Keeps the store's `locked` flag in step with the app lock, sends the shared read mark for the chat that
 * is on screen (focused, app in the foreground, not locked, not behind the sidebar drawer or a sheet), and keeps this device's mute list loaded: a load that
 * failed is retried with a back-off, and every bot's list is asked for again when the app returns to the foreground or
 * the bot reconnects, which is also how a mute made on another device arrives.
 */
export function useReadMarks(lock?: LockSource) {
  useEffect(() => {
    const app = useApp.getState();
    app.setLocked(lock?.getState().locked ?? false);
    const unlock = lock?.subscribe((state) => useApp.getState().setLocked(state.locked));

    const marker = createReadMarker({
      send: async (serverId, chatId, position) => {
        const server = useApp.getState().servers.find((x) => x.id === serverId);
        if (!server) return;
        const before = useApp.getState().runtime[serverId]?.chats[chatId];
        // Read at once on this device; the server's answer (or its next update) replaces the guess.
        useApp.getState().setLocalRead(serverId, chatId, position);
        try {
          const data = await api<{ chat?: Chat }>(server, `/api/chats/${encodeURIComponent(chatId)}/read`, { method: 'POST', body: JSON.stringify({ position }) });
          // A newer copy of the chat that arrived while this was in flight is the fresher word; the answer is older.
          if (data?.chat && useApp.getState().runtime[serverId]?.chats[chatId] === before) useApp.getState().applyChat(serverId, data.chat);
        } catch (e) {
          if (useApp.getState().localRead[localKey(serverId, chatId)] === position) useApp.getState().setLocalRead(serverId, chatId);
          throw e;
        }
      },
      current: (serverId, chatId) => {
        const s = useApp.getState();
        return { presence: presenceOf(s), chat: s.runtime[serverId]?.chats[chatId] };
      },
      setTimer: (fn, ms) => setTimeout(fn, ms),
      clearTimer: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
    });

    let disposed = false;
    const busy = new Set<string>();
    const attempts = new Map<string, number>();
    const retry = new Map<string, ReturnType<typeof setTimeout>>();
    const hasMuteList = (server: Server | undefined): server is Server => !!server && !!useApp.getState().runtime[server.id]?.info?.features?.mute;

    const loadMutes = async (server: Server) => {
      const key = pushPrefsKey(server);
      const timer = retry.get(key);
      if (timer !== undefined) { clearTimeout(timer); retry.delete(key); }
      if (busy.has(key)) return;
      busy.add(key);
      let loaded: PushPrefs | undefined;
      try { loaded = await usePushPrefs.getState().load(server); } finally { busy.delete(key); }
      if (disposed) return;
      if (loaded) { attempts.delete(key); return; }
      const n = attempts.get(key) ?? 0;
      attempts.set(key, n + 1);
      retry.set(key, setTimeout(() => {
        retry.delete(key);
        const again = useApp.getState().servers.find((x) => x.id === server.id);
        if (!disposed && hasMuteList(again)) void loadMutes(again);
      }, MUTE_RETRY_MS[Math.min(n, MUTE_RETRY_MS.length - 1)]));
    };

    let previous: { serverId: string; chatId: string } | undefined;
    let wasForeground = app.foreground;
    const status = new Map<string, string | undefined>();
    const check = () => {
      const s = useApp.getState();
      const open = s.visibleChat;
      // The chat just left gets one more look so it forgets what it sent and can be marked again when reopened.
      if (previous && (previous.serverId !== open?.serverId || previous.chatId !== open?.chatId)) marker.update(previous.serverId, previous.chatId);
      previous = open;
      if (open) marker.update(open.serverId, open.chatId);

      const comingBack = s.foreground && !wasForeground;
      wasForeground = s.foreground;
      for (const server of s.servers) {
        const now = s.runtime[server.id]?.status;
        const reconnected = now === 'online' && status.get(server.id) !== 'online';
        status.set(server.id, now);
        if (!hasMuteList(server)) continue;
        const key = pushPrefsKey(server);
        const missing = usePushPrefs.getState().byServer[key] === undefined && !retry.has(key);
        if (missing || (s.foreground && (comingBack || reconnected))) void loadMutes(server);
      }
    };
    const unsubscribe = useApp.subscribe(check);
    check();
    return () => {
      disposed = true;
      unsubscribe();
      unlock?.();
      for (const timer of retry.values()) clearTimeout(timer);
      retry.clear();
      marker.dispose();
    };
  }, [lock]);
}
