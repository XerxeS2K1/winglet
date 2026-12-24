import type { Chat } from './types';

/**
 * Unread bot replies. The server keeps two marks per chat: `reply_pos` (the newest reply that notifies) and
 * `read_pos` (how far anyone has read; shared by every device). A chat is unread while the first is past the second.
 * A server without the feature sends neither field, and then nothing is unread and nothing is ever sent back.
 * Pure on purpose: no store, no react-native, so the phone and the web app run the same code.
 */
type Marks = Pick<Chat, 'reply_pos' | 'read_pos'>;

const isMark = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n);

export function isUnread(chat: Marks | null | undefined, muted: boolean): boolean {
  if (!chat || muted) return false;
  return isMark(chat.reply_pos) && isMark(chat.read_pos) && chat.reply_pos > chat.read_pos;
}

/** How many of `chats` are unread. `muted` says whether a chat is muted on this device (default: none are). */
export function unreadCount(chats: Iterable<Chat>, muted: (chat: Chat) => boolean = () => false): number {
  let n = 0;
  for (const chat of chats) if (isUnread(chat, muted(chat))) n++;
  return n;
}

/** Whether `chatId` is muted in a push-prefs `muted` map (chat id or "*" to the time the mute ends; 0 means until turned back on). */
export function isMuted(muted: Record<string, number> | undefined, chatId: string, nowSeconds = Date.now() / 1000): boolean {
  return [chatId, '*'].some((key) => {
    const until = muted?.[key];
    return until !== undefined && (until === 0 || until > nowSeconds);
  });
}

/**
 * The chat as the server sent it (a chat list, a `chat.update`, or the answer to a read mark). The server is the
 * authority for both marks and they may go DOWN: deleting the newest reply (or a regenerate that removes it) puts
 * `reply_pos` back on the earlier reply, and positions are row ids, so a new reply can reuse a deleted one's number
 * (the server then sets `read_pos` below it). So the numbers are taken as given, never `max()`ed with older ones.
 * Only a field the event did not carry at all (an event built without the marks) keeps the value already held.
 */
export function mergeChat(previous: Chat | undefined, next: Chat): Chat {
  if (!previous) return next;
  const reply_pos = isMark(next.reply_pos) ? next.reply_pos : previous.reply_pos;
  const read_pos = isMark(next.read_pos) ? next.read_pos : previous.read_pos;
  if (reply_pos === next.reply_pos && read_pos === next.read_pos) return next;
  return { ...next, ...(reply_pos !== undefined ? { reply_pos } : {}), ...(read_pos !== undefined ? { read_pos } : {}) };
}

/**
 * What the phone or browser is showing right now. A chat is on screen only when its screen is focused (`visibleChat`
 * is set on focus and cleared on blur), the app is in the foreground, the app lock is not covering it, and nothing else
 * is drawn over it (`covered`).
 */
export type Presence = { foreground: boolean; locked?: boolean; /** Something is drawn over the chat (the sidebar drawer, a sheet, a photo viewer): it is still focused, but nobody can see it. */ covered?: boolean; visibleChat?: { serverId: string; chatId: string } };

/** Whether `chatId` of `serverId` is on screen right now. */
export function onScreen(presence: Presence, serverId: string, chatId: string): boolean {
  const open = presence.visibleChat;
  return presence.foreground && !presence.locked && !presence.covered && !!open && open.serverId === serverId && open.chatId === chatId;
}

/**
 * The position to mark read for `chat`, or null. Only a chat that is on screen (see `onScreen`) and has a reply
 * past the read mark. Never a position that is not above `read_pos`.
 */
export function readTarget(presence: Presence, serverId: string, chat: Chat | null | undefined): number | null {
  if (!chat || !onScreen(presence, serverId, chat.id)) return null;
  if (!isMark(chat.reply_pos) || !isMark(chat.read_pos)) return null;
  return chat.reply_pos > chat.read_pos ? chat.reply_pos : null;
}

/**
 * Whether this device's mute list is settled for a bot: it has loaded once, or the bot has no mute list at all
 * (its info is known and says so). Until then nothing is shown as unread, so muted chats never flash.
 */
export function muteListKnown(loaded: boolean, info: { features?: { mute?: boolean } } | undefined): boolean {
  return loaded || (!!info && !info.features?.mute);
}

/** The key of a chat's optimistic read mark in the store (`localRead`). */
export const localKey = (serverId: string, chatId: string) => JSON.stringify([serverId, chatId]);

/**
 * The chat with this device's optimistic read mark applied: after a mark is sent the chat reads as read at once,
 * without waiting for the server's answer. Never above the server's `reply_pos`, never below its `read_pos`.
 * The mark is dropped (by the store) as soon as the server's next copy of the chat arrives.
 */
export function withLocalRead(chat: Chat, local: number | undefined): Chat {
  if (!isMark(local) || !isMark(chat.reply_pos) || !isMark(chat.read_pos)) return chat;
  const read_pos = Math.min(Math.max(chat.read_pos, local), chat.reply_pos);
  return read_pos === chat.read_pos ? chat : { ...chat, read_pos };
}

/** What decides whether a chat shows as unread on this device. */
export type UnreadInput = {
  presence: Presence;
  serverId: string;
  chat: Chat;
  /** This bot's mute map, once loaded (undefined until then or when the bot has no mute list). */
  muted: Record<string, number> | undefined;
  /** False until the mute map has loaded once (see `muteListKnown`): nothing shows as unread before that. */
  muteKnown: boolean;
  /** This device's optimistic read mark for the chat, if a mark is in flight. */
  local?: number;
  /** Chats this device hides as archived do not count or show. */
  archived?: boolean;
  nowSeconds?: number;
};

/** The single rule for dots, bold titles and counts: unread, not muted, not archived here, not on screen. */
export function chatUnread({ presence, serverId, chat, muted, muteKnown, local, archived, nowSeconds }: UnreadInput): boolean {
  if (!muteKnown || archived) return false;
  return unreadShown(presence, serverId, withLocalRead(chat, local), isMuted(muted, chat.id, nowSeconds));
}

/**
 * Whether to show `chat` as unread. The chat you are looking at is being read this moment (its mark is on the way),
 * so it does not flash a dot or a count in the half second before the mark lands.
 */
export function unreadShown(presence: Presence, serverId: string, chat: Chat, muted: boolean): boolean {
  return isUnread(chat, muted) && readTarget(presence, serverId, chat) === null;
}
