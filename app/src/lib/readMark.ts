import { onScreen, readTarget, type Presence } from './unread';
import type { Chat } from './types';

export const READ_MARK_DELAY_MS = 800;

type Deps = {
  /** Sends the mark. Failures are swallowed here; the caller never sees them. (`position` is the chat's `reply_pos`.) */
  send: (serverId: string, chatId: string, position: number) => Promise<unknown>;
  /** The current chat and what is on screen, read when the timer fires (not when it was set). */
  current: (serverId: string, chatId: string) => { presence: Presence; chat: Chat | undefined };
  setTimer: (fn: () => void, ms: number) => unknown;
  clearTimer: (handle: unknown) => void;
  delay?: number;
};

type Pending = { handle: unknown; position: number };

/**
 * Sends the shared read mark for the chat that is open and visible. Streaming and bursts of replies move
 * `reply_pos` many times; each change restarts one timer per chat, so a burst is one call carrying the latest position.
 * A position is sent once per look (a failed send, or a server copy that lowers the marks below it, makes it eligible again), and only while the chat is still open and visible when the timer fires.
 */
export function createReadMarker(deps: Deps) {
  const delay = deps.delay ?? READ_MARK_DELAY_MS;
  const pending = new Map<string, Pending>();
  const sent = new Map<string, number>();
  /** The copy of the chat a position was sent from, and the positions whose answer has not come back yet. */
  const sentFrom = new Map<string, Chat | undefined>();
  const inFlight = new Map<string, number>();
  const keyOf = (serverId: string, chatId: string) => `${serverId}\u0000${chatId}`;

  const cancel = (key: string) => {
    const p = pending.get(key);
    if (p) { deps.clearTimer(p.handle); pending.delete(key); }
  };

  /** Call whenever the chat, the foreground state or the visible chat may have changed. */
  function update(serverId: string, chatId: string) {
    const key = keyOf(serverId, chatId);
    const { presence, chat } = deps.current(serverId, chatId);
    const was = sent.get(key);
    if (was !== undefined && chat) {
      // The server has taken a mark at least this far: what was sent is settled, and the server's numbers rule from here
      // (a deleted reply's position can be reused by a new reply that the server then counts as unread again).
      if (typeof chat.read_pos === 'number' && chat.read_pos >= was) sent.delete(key);
      // A newer copy of the chat puts the marks below what was sent (the server lowered read_pos, or the reply went away)
      // and no send is out: what was sent no longer holds, so the position may go again. The same copy seen again does not
      // count, or a lost answer would be asked for over and over.
      else if (!inFlight.has(key) && chat !== sentFrom.get(key)
        && ((typeof chat.read_pos === 'number' && chat.read_pos < was) || (typeof chat.reply_pos === 'number' && chat.reply_pos < was))) sent.delete(key);
    }
    const position = readTarget(presence, serverId, chat);
    if (position === null) {
      cancel(key);
      // Left the chat, the app, or behind the lock: coming back may try again, but a position in flight is not sent twice.
      if (!onScreen(presence, serverId, chatId)) sent.delete(key);
      return;
    }
    if (position <= (sent.get(key) ?? 0)) { cancel(key); return; }
    if (pending.get(key)?.position === position) return;
    cancel(key);
    const handle = deps.setTimer(() => {
      pending.delete(key);
      const now = deps.current(serverId, chatId);
      const target = readTarget(now.presence, serverId, now.chat);
      if (target === null || target <= (sent.get(key) ?? 0)) return;
      sent.set(key, target);
      sentFrom.set(key, now.chat);
      inFlight.set(key, target);
      const answered = () => { if (inFlight.get(key) === target) inFlight.delete(key); };
      // A failed mark must not stand in for a sent one: the next change of the chat tries the same position again.
      const failed = () => { answered(); if (sent.get(key) === target) sent.delete(key); };
      try { void Promise.resolve(deps.send(serverId, chatId, target)).then(answered, failed); } catch { failed(); /* never shown */ }
    }, delay);
    pending.set(key, { handle, position });
  }

  function dispose() { for (const key of [...pending.keys()]) cancel(key); sent.clear(); sentFrom.clear(); inFlight.clear(); }

  return { update, dispose };
}
