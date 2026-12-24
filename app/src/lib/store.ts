import { phoneHello, phoneEvent, phoneDisconnect, phoneVisibility } from '../features/phone-tools/runtime';
import { create } from 'zustand';
import { useShallow } from 'zustand/react/shallow';
import { Platform } from 'react-native';
import { RecoveryCoordinator } from './recovery';
import { sound } from './sounds';
import { api, ApiError, signedApi, wsUrl } from './api';
import { needsSignature } from './commands';
import { cacheDeleteStrict, cacheGet, cacheKeys, cacheRemove, cacheSet, cacheSetStrict } from './cache';
import { mergeSnapshot } from '../features/event-replay/merge';
import { checkpointKeys, loadCheckpoint, planCheckpoint, savedRefsOf, type CheckpointPlan, type SavedRefs } from '../features/event-replay/checkpoint';
import { SyncSession, type ReplayCursor, type SyncHost } from '../features/event-replay/session';
import type { SyncSnapshot } from '../features/event-replay/protocol';
import { isActivity, isNotifiable, markFailed, mergeMessages, restoredFromCache } from './messages';
import { canCoalesce, createStreamBuffer } from './streamBuffer';
import { localKey, mergeChat } from './unread';
import { PERF_ON, perfMessageSent, perfMessageUpdate, perfSaveDone, perfSaveStart, perfSendEcho, perfSendStage } from './perf';
import { getJSON, setJSON } from './storage';
import { NEEDS_VERIFY } from './verify';
import { refreshNetworkNow } from './network';
import { AUTH_RECHECK_DELAYS_MS, confirmRejected, pause, type AuthAnswer } from './authCheck';
import { pushNative } from '../features/encrypted-push/native';
import { chatNoteTag, handledNoteTags, inboxNoteTag } from './handledNotifications';
import type { Attachment, Bot, BotRow, Chat, ConnStatus, DraftFile, InboxItem, Job, Me, Message, PauseState, PetSheet, Project, ProjectSnapshot, ReplyRef, Server, ServerInfo, TaskCapabilities, TaskEnvelope, TaskSnapshot, SyncState } from './types';
import { applyEvent, applySnapshot } from '../features/execution/model';
import { applyOrder, EMPTY_PROJECTS, readSnapshot } from '../features/projects/logic';

const SERVERS_KEY = 'winglet.servers';
const SELECTION_KEY = 'winglet.selection';
const TYPING_TTL_MS = 8000;
const HISTORY_LIMIT = 30;
/** The wire protocol this app speaks, and the oldest server protocol it still works with. */
export const APP_PROTOCOL = 1;
/** Server fields a server's other bots share with it. */
const SHARED_FIELDS = new Set(['url', 'token', 'deviceId', 'fingerprint', 'wsAuth']);
export const MIN_SERVER_PROTOCOL = 1;

export type Toast = { id: string; serverId: string; title: string; body: string; href?: string };

/** What the Connection screen shows; never contains tokens, URLs or message text. */
export type ConnDetail = {
  recovering: boolean;
  nextRetryAt?: number;
  lastError?: string;
  history: { t: number; status: string; note?: string }[];
};

export type OutboxEntry = {
  client_id: string; chat_id: string; text: string; created_at: number; failed?: boolean;
  failure?: string;
  attachments?: Attachment[]; reply_to?: ReplyRef;
};

export type SendOptions = { clientId?: string; liveOnly?: boolean; retryClientId?: string; attachments?: Attachment[]; replyTo?: ReplyRef;
  /** Internal composer boundary: content is now owned by the outbox, not necessarily delivered or persisted. */
  onAdmitted?: () => void };

export type ServerState = {
  status: ConnStatus;
  /** Ephemeral owner-only activity for every profile; never persisted with message history. */
  botActivity?: Record<string, import('./types').BotActivity>;
  conn: ConnDetail;
  info?: ServerInfo;
  compat?: 'update-app' | 'update-server';
  chats: Record<string, Chat>;
  messages: Record<string, Message[]>;
  deleted: Record<string, string[]>;
  loaded: Record<string, boolean>;
  inbox: Record<string, InboxItem>;
  pending: number;
  typing: Record<string, number>;
  outbox: OutboxEntry[];
  /** When the agent last finished a reply, for a moment of celebration on its face. */
  lastReplyAt?: number;
  /** This phone's role and main chat on the server (from hello). */
  me?: Me;
  /** New work is on hold on this server. */
  paused?: PauseState;
  /** The latest restart or update this phone heard about. */
  job?: Job;
  /** The agent's pet, its animated face: null when it has none, undefined until known. */
  pet?: PetSheet | null;
  /** Structured task activity per chat, from the server's `task.*` events and snapshots. */
  tasks: Record<string, TaskSnapshot>;
  /** What this server lets a client do to a delegated task; absent means unsupported. */
  taskCaps?: TaskCapabilities;
  /** Server-persisted folders for this bot's chats; undefined on a server without the feature. */
  projects?: ProjectSnapshot;
  /** How far this phone has caught up with the server's event journal (absent on older servers). */
  sync?: SyncState;
};

type Selection = { serverId?: string; chatId?: string };

type AppState = {
  ready: boolean;
  servers: Server[];
  runtime: Record<string, ServerState>;
  selection: Selection;
  toasts: Toast[];
  foreground: boolean;
  network: boolean;
  drafts: Record<string, string>;
  /** Files attached in each chat's composer, by draftKey. */
  draftFiles: Record<string, DraftFile[]>;
  /** The message each chat's composer is replying to, by draftKey. */
  replyTo: Record<string, ReplyRef>;
  /** The chat on screen right now: set while its screen is focused, cleared when it loses focus. */
  visibleChat?: { serverId: string; chatId: string };
  /** The app lock is covering the screen, so nothing is being read. Kept up to date from the lock by `useReadMarks`. */
  locked: boolean;
  /**
   * Something is drawn over the chat without blurring it (the sidebar drawer, a sheet, a full-screen photo), so nothing
   * is being read. Always `Object.keys(covers).length > 0`: never set by hand, only by `cover`. The always-visible wide sidebar never covers.
   */
  covered: boolean;
  /** How many surfaces are covering the chat, by reason (`drawer`, `sheet`, ...). A reason is gone from the map when its count reaches 0. */
  covers: Record<string, number>;
  /** Read marks this device has sent and the server has not answered yet (by `localKey`); dropped when the server's copy of the chat arrives. */
  localRead: Record<string, number>;
  init: () => Promise<void>;
  addServer: (server: Server) => Promise<void>;
  /** Change a saved server (a verified key, a new token); `reconnect` opens a fresh socket with it. */
  updateServer: (serverId: string, change: Partial<Server>, reconnect?: boolean) => Promise<void>;
  removeServer: (serverId: string, unpair?: boolean) => Promise<void>;
  select: (serverId?: string, chatId?: string) => void;
  setVisibleChat: (v?: { serverId: string; chatId: string }) => void;
  /**
   * A chat screen took focus. Returns what to call when it loses focus: that clears the visible chat only if no other
   * screen has taken focus since, so the order of one screen's blur and the next one's focus never matters
   * (opening a chat over a chat, or popping back to the one underneath).
   */
  focusChat: (v: { serverId: string; chatId: string }) => () => void;
  setLocked: (locked: boolean) => void;
  /**
   * Something started covering the chat. Returns the one call that ends it: it counts for each caller separately, so a
   * drawer and a sheet open together (or two sheets) uncover the chat only when the last one is gone, and calling the
   * release twice releases once. Hold it from an effect and return it as the cleanup, so an unmount cannot leave it stuck.
   */
  cover: (reason: string) => () => void;
  /** Show a chat as read up to `position` until the server answers; undefined drops it. */
  setLocalRead: (serverId: string, chatId: string, position?: number) => void;
  /** Take in a chat the server sent (a chat list entry, a chat.update, or the answer to a read mark). The server's marks are authoritative and may go down. */
  applyChat: (serverId: string, chat: Chat) => void;
  setForeground: (fg: boolean) => void;
  setNetwork: (online: boolean) => void;
  retryNow: (serverId: string) => void;
  hydrateChat: (serverId: string, chatId: string) => Promise<void>;
  /** Resolves false when the page couldn't be fetched (offline, a server error). */
  loadMessages: (serverId: string, chatId: string, older?: boolean) => Promise<boolean>;
  loadInbox: (serverId: string) => Promise<void>;
  loadPet: (serverId: string) => Promise<void>;
  /** Fetch the bounded structured task snapshot for a chat (after opening it, reconnecting, or starting work). */
  loadTask: (serverId: string, chatId: string, force?: boolean) => Promise<void>;
  /** Match a server's other bots to the list it sent: add new ones, drop removed ones, keep names current. */
  syncBots: (serverId: string, bots: BotRow[]) => Promise<void>;
  sendMessage: (serverId: string, chatId: string, text: string, opts?: string | SendOptions) => Promise<void>;
  updateDraftFiles: (serverId: string, chatId: string, fn: (files: DraftFile[]) => DraftFile[]) => void;
  setReplyTo: (serverId: string, chatId: string, ref?: ReplyRef) => void;
  discardMessage: (serverId: string, chatId: string, clientId: string) => void;
  setDraft: (serverId: string, chatId: string, text: string) => void;
  respond: (serverId: string, itemId: string, reply: { choice?: string; answer?: string | string[] }) => Promise<void>;
  createChat: (serverId: string, title?: string) => Promise<Chat | undefined>;
  /** Add or replace a chat the server just made (a branch) and leave its history to load. */
  upsertChat: (serverId: string, chat: Chat) => void;
  renameChat: (serverId: string, chatId: string, title: string) => Promise<void>;
  deleteChat: (serverId: string, chatId: string) => Promise<void>;
  /** Read the server's project snapshot again (after a conflict, or opening the Projects screen). */
  loadProjects: (serverId: string) => Promise<void>;
  createProject: (serverId: string, name: string) => Promise<Project | undefined>;
  renameProject: (serverId: string, projectId: string, name: string) => Promise<boolean>;
  setProjectArchived: (serverId: string, projectId: string, archived: boolean) => Promise<boolean>;
  reorderProjects: (serverId: string, ids: string[]) => Promise<boolean>;
  deleteProject: (serverId: string, projectId: string) => Promise<boolean>;
  /** Move an accessible chat into a project, or out of every project with null. */
  moveChatToProject: (serverId: string, chatId: string, projectId: string | null) => Promise<boolean>;
  /** Start a chat inside a project; it is a normal chat with its own Hermes session. */
  createChatInProject: (serverId: string, projectId: string, title?: string) => Promise<Chat | undefined>;
  /** Ask the server for the authoritative state again after a catch-up it couldn't prove. */
  resyncNow: (serverId: string) => void;
  toast: (t: Omit<Toast, 'id'>) => void;
  dismissToast: (id: string) => void;
  clearCache: () => Promise<void>;
};

export const emptyRuntime = (): ServerState => ({
  status: 'connecting', conn: { recovering: false, history: [] }, chats: {}, messages: {}, deleted: {}, loaded: {},
  inbox: {}, pending: 0, typing: {}, outbox: [], tasks: {},
});

export const draftKey = (serverId: string, chatId: string) => `${serverId}:${chatId}`;

/** This phone's main chat with a bot: the shared one for owners, a member's own one otherwise. */
export const homeChat = (rt?: ServerState) => rt?.me?.home_chat ?? 'general';

/** Owners can approve commands and manage the server; members chat in their own chats. */
export const isOwner = (rt?: ServerState) => rt?.me?.role === 'owner';

const connections = new Map<string, Connection>();
/** Connections a replacement has taken over from: allowed one last save, of the cursor they still hold. */
const retiring = new Set<Connection>();
const coordinator = new RecoveryCoordinator();
/** A cursor exists only alongside the durable state checkpoint which covers it. */
const replayCursors = new Map<string, ReplayCursor>();
/** What each bot's checkpoint already holds on disk, so a save writes only what changed. */
const checkpointSaved = new Map<string, SavedRefs>();
/** Bots whose pre-split whole-state record has been retired, and those whose retirement still owes a write. */
const retired = new Set<string>();
const retirePending = new Set<string>();
/** Page records of chats this phone no longer holds, by exact key: removed after the next save. */
const prunePages = new Set<string>();
/** Bots whose page records have been swept this launch: that is a launch-time job, not a per-save one. */
const sweptPages = new Set<string>();
/**
 * The v2 whole-chat records this launch loaded, by bot. They are the only copy of that history until a
 * v3 save commits; once one has, they are dead weight and removed by the same hygiene pass.
 */
const legacyRecords = new Map<string, string[]>();
/**
 * One checkpoint save at a time per bot. The storage queue orders each individual write, but a save is
 * several of them, so a replacement socket and the connection it retired could otherwise interleave at
 * a key boundary and undo each other. Keyed by bot, so different bots keep saving concurrently.
 */
const saveChains = new Map<string, Promise<unknown>>();
/** A save that never settles must not hold every later save for its bot: after this the next one runs. */
const SAVE_CHAIN_WAIT_MS = 10_000;
/**
 * The save each bot is currently running, by number. The chain above normally keeps two saves for one
 * bot apart, but its bound lets a later save start while an earlier one is still on the disk. A save
 * whose connection has been replaced is older than the state the later save is about to write, so it
 * has to stop at the first key after that one started rather than race it.
 */
const latestSave = new Map<string, number>();
let saveSeq = 0;
/** Per-bot send queue: keeps messages in order, and stops at the first one the network loses. */
const sendChains = new Map<string, Promise<void>>();
/** Last structured-task fetch per server+chat, so opening a sheet repeatedly doesn't hammer the server. */
const taskLoads = new Map<string, number>();
const sendPaused = new Set<string>();

/** A network failure is worth retrying later; an HTTP error from the server is not. */
const isNetworkError = (e: unknown) => !(e instanceof ApiError) || e.status === 0;

/**
 * Every record key this save left owning state: the keys it wrote, and for each chat the chunk keys the
 * meta names plus its tombstone record. Hygiene must never delete one of these, whatever an earlier save
 * queued for removal.
 */
function checkpointOwned(serverId: string, plan: CheckpointPlan): Set<string> {
  const keys = checkpointKeys(serverId);
  const owned = new Set<string>();
  for (const { key } of plan.write) owned.add(key);
  for (const [chatId, chat] of Object.entries(plan.saved.chats)) {
    for (const key of chat.keys) owned.add(key);
    owned.add(keys.tombstones(chatId));
  }
  owned.add(keys.meta);
  owned.add(keys.cursor);
  return owned;
}

/**
 * Remove the records of chats this phone no longer holds (a deleted chat must not keep its text and its
 * rows on disk), then retire the pre-split whole-state record once a save covers it. Removal is by exact
 * key, so a chat id that prefixes another stays put. All of it is cache hygiene rather than data: a
 * failure is kept for the next save and never fails this save, moves its cursor, or throws.
 *
 * `owned` is what the save that just committed wrote and named, and no key in it is ever deleted here.
 * Chunk keys are index-based, so a key a chat stopped owning — queued for removal by an earlier save
 * whose delete failed — is commonly owned again: the chat regrows past the same boundary, this save
 * writes `…:c:<chat>:1` and names it in the meta, and deleting it would leave the meta naming a record
 * that is not on the disk, with a restore coming back short of those messages. A key that is owned again
 * is therefore not "still owed": it is live, and it leaves the queue.
 */
async function afterSaveHygiene(serverId: string, owned: Set<string>) {
  for (const key of [...prunePages]) {
    if (owned.has(key)) { prunePages.delete(key); continue; }
    try { await cacheDeleteStrict(key); prunePages.delete(key); } catch { /* retried on the next save */ }
  }
  if (!retired.has(serverId)) retirePending.add(serverId);
  for (const id of [...retirePending]) {
    try { await cacheSetStrict(checkpointKeys(id).base, { v: 2, retired: true }); retirePending.delete(id); retired.add(id); }
    catch { /* retried on the next save */ }
  }
  // The v2 records, once a v3 save has committed: the cursor it wrote is the last record of the save, so
  // the state on disk is complete without them. Keep them on any failure and try again next save.
  for (const [id, records] of [...legacyRecords]) {
    try {
      for (const key of records) await cacheDeleteStrict(key);
      legacyRecords.delete(id);
    } catch { /* retried on the next save */ }
  }
}

/**
 * Remove records no checkpoint names — one a previous build wrote, or one an interrupted prune left —
 * once per launch, after a load that succeeded. Only exact keys are removed, a key the meta names is
 * never touched, and a storage that cannot list its keys ends the sweep instead of guessing, so a failed
 * load sweeps nothing.
 */
async function sweepPageRecords(serverId: string, named: string[]) {
  if (sweptPages.has(serverId)) return;
  sweptPages.add(serverId);
  const keys = checkpointKeys(serverId);
  const keep = new Set(named);
  // Both layouts' page records are listed: a v3 checkpoint does not name any v2 record, so the whole of
  // the old layout goes; a v2 checkpoint names its own, so they stay.
  const prefixes = [keys.chunkPrefix, keys.tombPrefix, keys.v2.chat(''), keys.v2.meta, keys.v2.cursor];
  try {
    for (const prefix of prefixes) {
      for (const key of await cacheKeys(prefix)) {
        if (keep.has(key)) continue;
        try { await cacheDeleteStrict(key); } catch { /* retried at the next launch */ }
      }
    }
  } catch { /* nothing to sweep, or nothing that can be listed */ }
}

/**
 * Whether a save may start: the live connection always may, a connection being retired may only while
 * its cursor is still ahead of the one on disk and of the same scope. A save that starts here and loses
 * the race later is stopped write by write, so this is only the cheap early rejection.
 */
const cursorAllowed = (serverId: string, conn: Connection, cursor: ReplayCursor) => {
  if (connections.get(serverId) === conn) return true;
  const known = replayCursors.get(serverId);
  if (!retiring.has(conn) || !known || known.scope !== cursor.scope) return false;
  return cursor.cursor >= known.cursor;
};

/** Resolves when this bot's previous save settled — either way — or when waiting stops being worth it. */
const afterPreviousSave = (previous: Promise<unknown>) => new Promise<void>((resolve) => {
  let done = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const finish = () => {
    if (done) return;
    done = true;
    if (timer !== undefined) clearTimeout(timer);
    resolve();
  };
  timer = setTimeout(finish, SAVE_CHAIN_WAIT_MS);
  (timer as any)?.unref?.();
  previous.then(finish, finish);
});

/** Queue one save behind this bot's previous one; a failure is reported to its caller, not to the chain. */
const chainedSave = (serverId: string, run: () => Promise<void>): Promise<void> => {
  const next = afterPreviousSave(saveChains.get(serverId) ?? Promise.resolve()).then(run);
  saveChains.set(serverId, next.then(() => undefined, () => undefined));
  return next;
};

const isLocal = (m: Message) => m.status === 'pending' || m.status === 'queued' || m.status === 'failed';
/** Takes down this phone's notifications that carry these server tags. Notifications are only ever removed, never made. */
export function clearNotifications(serverId: string, tags: string[]) {
  const server = useApp.getState().servers.find((s) => s.id === serverId);
  if (!pushNative?.clear || !server?.deviceId || !tags.length) return;
  try { pushNative.clear(server.id, server.deviceId, tags); } catch { /* nothing to take down */ }
}

export const useApp = create<AppState>((set, get) => {
  // Streamed updates wait here for the end of the frame (see streamBuffer.ts). Every place that changes the messages some
  // other way calls streamed.flush() first, once, where it happens: handleEvent (finish, error, new message, delete, any
  // other event), a dropped connection, background, a chat switch, a reload, a resync snapshot,
  // deleting a chat. Nothing is flushed twice. hydrateChat also writes messages without a flush; the updated_at guard in
  // upsertMessage keeps an older copy from overwriting a newer one.
  const patch = (serverId: string, fn: (s: ServerState) => Partial<ServerState>) =>
    set((state) => {
      if (!state.servers.some((server) => server.id === serverId)) return state;
      const current = state.runtime[serverId] ?? emptyRuntime();
      return { runtime: { ...state.runtime, [serverId]: { ...current, ...fn(current) } } };
    });
  // Which chat screen last took focus (see focusChat).
  let focusOwner = 0;
  const localPrefix = (serverId: string) => `${JSON.stringify([serverId]).slice(0, -1)},`;
  const dropLocalRead = (serverId: string) => {
    const keep = Object.entries(get().localRead).filter(([key]) => !key.startsWith(localPrefix(serverId)));
    if (keep.length !== Object.keys(get().localRead).length) set({ localRead: Object.fromEntries(keep) });
  };

  const upsertMessage = (serverId: string, chatId: string, message: Message) =>
    patch(serverId, (s) => {
      if (s.deleted[chatId]?.includes(message.id)) return {};
      const list = s.messages[chatId] ?? [];
      const clientId = message.meta?.client_id;
      const idx = list.findIndex((m) => m.id === message.id || (clientId && m.meta?.client_id === clientId));
      const have = idx >= 0 ? list[idx] : undefined;
      // A streamed edit to a message already in place: swap that one row, no re-sort of the chat.
      if (have && have.id === message.id && !isLocal(have) && !isLocal(message)
        && (message.position ?? have.position) === have.position) {
        if (message.updated_at < have.updated_at) return {};
        const next = list.slice();
        next[idx] = message.position === have.position ? message : { ...message, position: have.position };
        return { messages: { ...s.messages, [chatId]: next } };
      }
      const next = idx >= 0 ? list.map((m, i) => (i === idx ? message : m)) : [...list, message];
      return { messages: { ...s.messages, [chatId]: mergeMessages(next, []) } };
    });

  const streamed = createStreamBuffer((serverId, chatId, message) => upsertMessage(serverId, chatId, message), { set: (fn, ms) => setTimeout(fn, ms), clear: (id) => clearTimeout(id as ReturnType<typeof setTimeout>) });

  const setLocalStatus = (serverId: string, chatId: string, clientId: string, status: Message['status']) =>
    patch(serverId, (s) => ({
      messages: { ...s.messages, [chatId]: (s.messages[chatId] ?? []).map((m) =>
        m.id === clientId && isLocal(m) ? { ...m, status } : m) },
    }));

  const saveOutbox = (serverId: string) => cacheSet(`outbox:${serverId}`, get().runtime[serverId]?.outbox ?? []);

  const projectLoads = new Map<string, number>();
  type ProjectGuard = { server: Server; snapshot: ProjectSnapshot | undefined };
  /** Late HTTP reads and failed optimistic writes cannot replace a newer live snapshot. */
  const setProjects = (serverId: string, snapshot: ProjectSnapshot, guard?: ProjectGuard) => {
    const currentServer = get().servers.find((s) => s.id === serverId);
    const runtime = get().runtime[serverId];
    if (!currentServer || !runtime) return;
    if (guard && (currentServer !== guard.server || runtime.projects !== guard.snapshot)) return;
    patch(serverId, () => ({ projects: snapshot }));
    cacheSet(`projects:${serverId}`, snapshot);
  };

  const requestId = (what: string) =>
    `project-${what}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

  /** A project change needs a live, feature-capable bot. It never joins the offline outbox. */
  const projectServer = (serverId: string): Server => {
    const state = get();
    const server = state.servers.find((s) => s.id === serverId);
    const runtime = state.runtime[serverId];
    if (!server) throw new Error('Pair a bot first.');
    if (!runtime?.info?.features?.projects) throw new Error("This server can't store projects yet. Update Winglet on the server.");
    if (!state.network || runtime.status !== 'online') throw new Error('Connect to your bot to change projects.');
    return server;
  };

  /** A 409 carries the server's current snapshot: adopt it so the UI rolls back to the truth. */
  const projectFailure = (serverId: string, error: unknown, guard?: ProjectGuard): Error => {
    if (error instanceof ApiError && error.data?.projects) setProjects(serverId, readSnapshot(error.data.projects), guard);
    return error instanceof Error ? error : new Error('The change did not go through.');
  };

  const updateOutbox = (serverId: string, fn: (o: OutboxEntry[]) => OutboxEntry[]) => {
    patch(serverId, (s) => ({ outbox: fn(s.outbox) }));
    saveOutbox(serverId);
  };

  const toast = (t: Omit<Toast, 'id'>) => {
    if (t.body === NEEDS_VERIFY) return; // the Verify this phone sheet is already explaining it
    const id = Math.random().toString(36).slice(2);
    set((state) => ({ toasts: [...state.toasts.slice(-2), { ...t, id }] }));
    setTimeout(() => get().dismissToast(id), 5000);
  };

  const persist = () => setJSON(SERVERS_KEY, get().servers);

  const note = (serverId: string, status: string, extra?: string) =>
    patch(serverId, (s) => {
      const last = s.conn.history[s.conn.history.length - 1];
      if (last && last.status === status && last.note === extra) return {};
      return { conn: { ...s.conn, history: [...s.conn.history.slice(-(HISTORY_LIMIT - 1)), { t: Date.now(), status, note: extra }] } };
    });

  /** Drop everything the app holds for a deleted chat and move off it if it was open. */
  const forgetChat = (serverId: string, chatId: string) => {
    patch(serverId, (s) => {
      const { [chatId]: _chat, ...chats } = s.chats;
      const { [chatId]: _messages, ...messages } = s.messages;
      const { [chatId]: _deleted, ...deleted } = s.deleted;
      const { [chatId]: _loaded, ...loaded } = s.loaded;
      const { [chatId]: _typing, ...typing } = s.typing;
      const { [chatId]: _task, ...tasks } = s.tasks;
      return { chats, messages, deleted, loaded, typing, tasks, outbox: s.outbox.filter((o) => o.chat_id !== chatId) };
    });
    const key = draftKey(serverId, chatId);
    set((state) => {
      const { [key]: _draft, ...drafts } = state.drafts;
      const { [key]: _files, ...draftFiles } = state.draftFiles;
      const { [key]: _reply, ...replyTo } = state.replyTo;
      return { drafts, draftFiles, replyTo };
    });
    // A read mark still in flight leaves an optimistic guess behind; the chat is gone, so the guess goes with it.
    set((state) => {
      const { [localKey(serverId, chatId)]: _guess, ...localRead } = state.localRead;
      return { localRead };
    });
    saveOutbox(serverId);
    cacheRemove(`msgs:${serverId}:${chatId}`);
    const { selection, select } = get();
    if (selection.serverId === serverId && selection.chatId === chatId) select(serverId, homeChat(get().runtime[serverId]));
  };

  /** Deliver one queued message. Network failures pause the queue (order matters); HTTP errors fail it. */
  const deliver = async (serverId: string, entry: OutboxEntry) => {
    const server = get().servers.find((s) => s.id === serverId);
    const queued = get().runtime[serverId]?.outbox.find((o) => o.client_id === entry.client_id);
    if (!server || !queued || queued.failed) return;
    if (sendPaused.has(serverId) || get().runtime[serverId]?.status !== 'online') {
      sendPaused.add(serverId);
      if (PERF_ON) perfSendStage(entry.client_id, 'deferred', { online: get().runtime[serverId]?.status === 'online' });
      setLocalStatus(serverId, entry.chat_id, entry.client_id, 'queued');
      return;
    }
    setLocalStatus(serverId, entry.chat_id, entry.client_id, 'pending');
    try {
      if (entry.reply_to?.quote && get().runtime[serverId]?.info?.features?.quoted_comments !== true) {
        throw new ApiError("This server does not support exact quotes. Update the plugin or remove the quote; it was not sent.", 409);
      }
      if (PERF_ON) perfSendStage(entry.client_id, 'post-start', { len: entry.text.length });
      const data = await api<{ message: Message }>(server, `/api/chats/${encodeURIComponent(entry.chat_id)}/messages`, {
        method: 'POST', body: JSON.stringify({
          text: entry.text, client_id: entry.client_id,
          ...(entry.attachments?.length ? { attachments: entry.attachments.map((a) => a.id).filter(Boolean) } : {}),
          ...(entry.reply_to ? { reply_to: entry.reply_to.id, ...(entry.reply_to.quote ? { quote: entry.reply_to.quote } : {}) } : {}),
        }),
      });
      if (PERF_ON) perfSendStage(entry.client_id, 'http-return');
      upsertMessage(serverId, entry.chat_id, data.message);
      updateOutbox(serverId, (o) => o.filter((x) => x.client_id !== entry.client_id));
    } catch (e) {
      if (PERF_ON) perfSendStage(entry.client_id, 'http-error', { network: isNetworkError(e) });
      // A socket acknowledgement may have removed this send while HTTP was still in flight.
      // Its later failure must not pause unrelated messages or put the accepted send back in the outbox.
      if (!get().runtime[serverId]?.outbox.some((o) => o.client_id === entry.client_id)) return;
      if (isNetworkError(e)) {
        // Lost on the way (maybe after the server stored it): resend with the same id later.
        sendPaused.add(serverId);
        setLocalStatus(serverId, entry.chat_id, entry.client_id, 'queued');
        setTimeout(() => { if (get().runtime[serverId]?.status === 'online') flushOutbox(serverId); }, 5000);
      } else {
        const failure = (e as Error).message || 'The server refused this message.';
        updateOutbox(serverId, (o) => o.map((x) => (x.client_id === entry.client_id ? { ...x, failed: true, failure } : x)));
        patch(serverId, (s) => ({ messages: { ...s.messages, [entry.chat_id]: markFailed(s.messages[entry.chat_id] ?? [], entry.client_id, failure) } }));
      }
    }
  };

  const enqueue = (serverId: string, entry: OutboxEntry) => {
    const chain = (sendChains.get(serverId) ?? Promise.resolve()).then(() => deliver(serverId, entry));
    sendChains.set(serverId, chain);
    return chain;
  };

  /** Resend everything still queued for this bot, oldest first. */
  const flushOutbox = (serverId: string) => {
    sendPaused.delete(serverId);
    const entries = [...(get().runtime[serverId]?.outbox ?? [])].filter((o) => !o.failed)
      .sort((a, b) => a.created_at - b.created_at);
    entries.forEach((entry) => enqueue(serverId, entry));
  };

  const localMessage = (entry: OutboxEntry): Message => ({
    id: entry.client_id, chat_id: entry.chat_id, role: 'user', text: entry.text, status: entry.failed ? 'failed' : 'queued',
    meta: { client_id: entry.client_id, ...(entry.attachments?.length ? { attachments: entry.attachments } : {}),
      ...(entry.failure ? { delivery_error: entry.failure } : {}),
      ...(entry.reply_to ? { reply_to: entry.reply_to } : {}) },
    created_at: entry.created_at, updated_at: entry.created_at,
  });

  const handleEvent = (serverId: string, ev: any, replayed = false) => {
    const server = get().servers.find((s) => s.id === serverId);
    if (!server) return;
    if (canCoalesce(ev)) {
      // Only the bookkeeping that must see every update runs here; the store write waits for the end of the frame.
      const m = ev.message as Message;
      if (PERF_ON) perfMessageUpdate(`${serverId}:${ev.chat_id}`, { id: m.id, streaming: true, hasText: !isActivity(m) && m.text.trim() !== '' }, replayed);
      streamed.add(serverId, ev.chat_id, m);
      return;
    }
    streamed.flush();
    if (typeof ev.type === 'string' && ev.type.startsWith('phone_tool.')) { phoneEvent(serverId, ev); return; }
    switch (ev.type) {
      case 'hello': {
        const chats: Record<string, Chat> = {};
        for (const c of ev.chats as Chat[]) chats[c.id] = c;
        const typing: Record<string, number> = {};
        for (const chatId of ev.typing ?? []) typing[chatId] = Date.now() + TYPING_TTL_MS;
        const info: ServerInfo = {
          version: ev.version ?? '', protocol: ev.protocol ?? 1, min_app_protocol: ev.min_app_protocol ?? 1,
          hermes_version: ev.hermes_version ?? '', features: ev.features ?? {},
        };
        const compat = info.min_app_protocol > APP_PROTOCOL ? 'update-app' as const
          : info.protocol < MIN_SERVER_PROTOCOL ? 'update-server' as const : undefined;
        const projects = ev.projects ? readSnapshot(ev.projects) : undefined;
        // Hearing from the server proves the phone is online, even if Android's flag has not caught up yet.
        if (!get().network) get().setNetwork(true);
        dropLocalRead(serverId);
        patch(serverId, () => ({ status: 'online', chats, typing, pending: ev.pending ?? 0, loaded: {}, info, compat,
          me: ev.me as Me | undefined, paused: (ev.paused ?? null) as PauseState, projects,
          // A fresh connection may be a restarted server: drop old task snapshots and refetch when visible.
          botActivity: ev.bot_activity ?? undefined,
          tasks: {}, taskCaps: { subagent_stop: info.features.subagent_stop === true } }));
        // From now on, send the token in the socket's first frame rather than the URL.
        if (server && info.features.ws_auth && !server.wsAuth) get().updateServer(serverId, { wsAuth: true });
        cacheSet(`chats:${serverId}`, chats);
        if (projects) cacheSet(`projects:${serverId}`, projects);
        if (server && ev.bot && JSON.stringify(ev.bot) !== JSON.stringify(server.bot)) {
          set((state) => ({ servers: state.servers.map((s) => (s.id === serverId ? { ...s, bot: ev.bot } : s)) }));
          persist();
        }
        get().loadInbox(serverId);
        get().loadPet(serverId);
        if (Array.isArray(ev.bots) && server && !server.parent) get().syncBots(serverId, ev.bots as BotRow[]);
        // A member can't open the shared main chat: point them at their own (also after a role change).
        const sel = get().selection;
        if (sel.serverId === serverId && sel.chatId && !chats[sel.chatId]) get().select(serverId, homeChat(get().runtime[serverId]));
        const vis = get().visibleChat;
        if (vis?.serverId === serverId) {
          get().loadMessages(serverId, vis.chatId);
          get().loadTask(serverId, vis.chatId, true);
        }
        if (info.features.phone_tools) phoneHello(server, event => connections.get(serverId)?.send(event));
        if (!info.features.event_replay) flushOutbox(serverId);
        break;
      }
      case 'task.snapshot': {
        const snapshot = ev.snapshot as TaskSnapshot | undefined;
        if (!snapshot || snapshot.chat_id !== ev.chat_id) break;
        patch(serverId, (s) => ({ tasks: { ...s.tasks, [ev.chat_id]: applySnapshot(s.tasks[ev.chat_id], snapshot) } }));
        break;
      }
      case 'task.event': {
        const event = ev.event;
        if (!event || typeof ev.turn_index !== 'number') break;
        const envelope: TaskEnvelope = { chat_id: ev.chat_id, turn_id: ev.turn_id ?? null,
          turn_index: ev.turn_index, seq: Number(ev.seq) || 0, event };
        patch(serverId, (s) => ({ tasks: { ...s.tasks, [ev.chat_id]: applyEvent(s.tasks[ev.chat_id], envelope) } }));
        break;
      }
      case 'message.new':
      case 'message.update': {
        const m = ev.message as Message;
        const before = get().runtime[serverId]?.messages[ev.chat_id]?.find((x) => x.id === m.id);
        upsertMessage(serverId, ev.chat_id, m);
        // Checked here so a release build does not even build the observation (isActivity, trim) on every update.
        if (PERF_ON && m.role === 'bot') perfMessageUpdate(`${serverId}:${ev.chat_id}`, { id: m.id, streaming: m.status === 'streaming', hasText: !isActivity(m) && m.text.trim() !== '' }, replayed);
        const clientId = m.meta?.client_id;
        if (PERF_ON && !replayed && m.role === 'user' && clientId) perfSendEcho(clientId);
        if (m.role === 'user' && clientId && get().runtime[serverId]?.outbox.some((o) => o.client_id === clientId)) {
          // The server has it (the HTTP reply may have been lost): it's no longer ours to resend.
          updateOutbox(serverId, (o) => o.filter((x) => x.client_id !== clientId));
        }
        const vis = get().visibleChat;
        const seeing = get().foreground && vis?.serverId === serverId && vis.chatId === ev.chat_id;
        // A reply ends the bot's turn. Its tool-progress bubbles arrive as final messages too, but it's still
        // working: Hermes only re-sends "typing" a moment later, and the chat shouldn't flicker in between.
        const finished = isNotifiable(m) && (!before || before.status === 'streaming') && (!before || m.updated_at >= before.updated_at);
        if (finished) {
          const wasTyping = !!get().runtime[serverId]?.typing[ev.chat_id];
          patch(serverId, (s) => {
            const typing = { ...s.typing };
            delete typing[ev.chat_id];
            return { typing, lastReplyAt: Date.now() };
          });
          // Once per turn, and only where you can see it land (elsewhere it toasts).
          if (wasTyping && seeing && !replayed) sound.reply();
        }
        if (finished && !seeing && get().foreground && server && !replayed) {
          const chat = get().runtime[serverId]?.chats[ev.chat_id];
          toast({ serverId, title: `${server.bot.title}${chat && chat.kind === 'chat' ? ` · ${chat.title}` : ''}`,
            body: m.text.slice(0, 140) || 'Sent an attachment', href: `/chat/${serverId}/${ev.chat_id}` });
        }
        break;
      }
      case 'message.delete':
        patch(serverId, (s) => ({
          messages: { ...s.messages, [ev.chat_id]: (s.messages[ev.chat_id] ?? []).filter((m) => m.id !== ev.message_id) },
          deleted: { ...s.deleted, [ev.chat_id]: [...new Set([...(s.deleted[ev.chat_id] ?? []), ev.message_id])] },
        }));
        break;
      case 'chat.update':
        if (ev.chat) get().applyChat(serverId, ev.chat);
        break;
      case 'chat.delete':
        forgetChat(serverId, ev.chat_id);
        break;
      case 'project.sync':
        if (ev.projects) setProjects(serverId, readSnapshot(ev.projects));
        break;
      case 'typing':
        patch(serverId, (s) => {
          const typing = { ...s.typing };
          if (ev.on) typing[ev.chat_id] = Date.now() + TYPING_TTL_MS;
          else delete typing[ev.chat_id];
          return { typing };
        });
        break;
      case 'system.paused':
        patch(serverId, () => ({ paused: (ev.paused ?? null) as PauseState }));
        break;
      case 'pet.update':
        get().loadPet(serverId);
        break;
      case 'bot.activity':
        if (!replayed) patch(serverId, () => ({ botActivity: ev.activities ?? undefined }));
        break;
      case 'system.bots':
        if (Array.isArray(ev.bots) && server && !server.parent) get().syncBots(serverId, ev.bots as BotRow[]);
        break;
      case 'system.job':
        if (ev.job) patch(serverId, () => ({ job: ev.job as Job }));
        break;
      case 'inbox.new':
      case 'inbox.update': {
        const item = ev.item as InboxItem;
        // A replayed event carries the count from when it was journaled, which can be older than what the
        // app already shows. A replay may not walk the badge backwards; live events still set it outright.
        patch(serverId, (s) => ({ inbox: { ...s.inbox, [item.id]: item },
          pending: ev.pending === undefined || typeof ev.pending !== 'number' ? s.pending
            : replayed ? Math.max(s.pending, ev.pending) : ev.pending }));
        // Answered or expired somewhere else, or while this phone was away (a replay): its alert has nothing left to say.
        if (item.kind !== 'result' && item.status !== 'pending') clearNotifications(serverId, [inboxNoteTag(item.id)]);
        // A member can't answer approvals; the card in their chat already says it's waiting for an owner.
        const actionable = item.kind !== 'result' && (item.kind !== 'approval' || isOwner(get().runtime[serverId]));
        if (!replayed && ev.type === 'inbox.new' && actionable && item.status === 'pending' && get().foreground && server) {
          if (get().foreground) sound.needsYou();
          toast({ serverId, title: `${server.bot.title} · ${item.title}`, body: item.body.slice(0, 140),
            href: `/inbox?server=${encodeURIComponent(serverId)}&item=${encodeURIComponent(item.id)}` });
        }
        // A finished routine result has no badge or sound; a quiet banner is its only sign in the open app.
        if (!replayed && ev.type === 'inbox.new' && item.kind === 'result' && get().foreground && server) {
          toast({ serverId, title: `${server.bot.title} · ${item.title}`, body: item.body.slice(0, 140),
            href: `/inbox?server=${encodeURIComponent(serverId)}&item=${encodeURIComponent(item.id)}` });
        }
        break;
      }
    }
  };

  /**
   * Bring one bot's socket up. A replaced connection first writes the burst it still holds, so its last
   * save is not refused as "Connection replaced"; the new socket opens at once either way, so a
   * reconnect after `init` stays synchronous.
   */
  const connect = (server: Server) => {
    const previous = connections.get(server.id);
    if (previous) {
      retiring.add(previous);
      // A close that throws — a wedged socket, a coordinator that refuses to let go — must neither stop
      // the replacement opening nor leave the old connection in the retiring set, where it would keep
      // the right to save for ever.
      void Promise.resolve().then(() => previous.close())
        .then(() => retiring.delete(previous), () => retiring.delete(previous));
    }
    startConnection(server);
  };

  const startConnection = (server: Server) => {
    const conn = new Connection(server, coordinator, {
      onEvent: (ev, replayed) => handleEvent(server.id, ev, replayed),
      sync: {
        read: () => replayCursors.get(server.id),
        write: (cursor) => chainedSave(server.id, async () => {
          const seq = ++saveSeq;
          latestSave.set(server.id, seq);
          streamed.flush(); // the saved state must not trail the cursor it is saved with
          const rt = get().runtime[server.id];
          if (!rt) throw Error('Connection replaced');
          // A replaced connection may still write the burst it owed, but never a cursor the checkpoint
          // has already moved past: the live session owns it. A removed bot has no runtime at all.
          if (!cursorAllowed(server.id, conn, cursor)) throw Error('Connection replaced');
          // Refs are captured before the first await, so what is remembered as saved is exactly what was
          // written. Dirty chat records first, then the rest of the state, then the cursor: a crash between
          // them can only leave the cursor behind its data, which replay repairs.
          const before = checkpointSaved.get(server.id);
          const plan = planCheckpoint(server.id, rt, cursor, before);
          const saveAt = PERF_ON ? perfSaveStart() : 0;
          for (const { key, value } of plan.write) {
            // A save whose connection has been replaced writes only while it is still the newest save of
            // its bot. The moment a later save starts — the chain's bound lets one start over a save the
            // device never answered, and a removed bot's saves stop being newest at once — its data is
            // older than what that save is writing, so it writes nothing at all, page records and cursor
            // alike: a page record landed after the later save's would leave the cursor ahead of its data,
            // and the refs that save recorded mean no later save rewrites that chat. A live save is
            // unchanged and always writes every key.
            const live = connections.get(server.id) === conn;
            if (!live && latestSave.get(server.id) !== seq) throw Error('Connection replaced');
            await cacheSetStrict(key, value);
          }
          if (PERF_ON) perfSaveDone(plan.write, saveAt); // counts and lengths only; after the last write
          checkpointSaved.set(server.id, plan.saved);
          if (connections.get(server.id) === conn) replayCursors.set(server.id, cursor);
          // A chat that was here for the last save and is gone from this one keeps records nobody reads:
          // deleted text left on disk, and rows that only ever grow. Queue their exact keys, then let the
          // hygiene below try them; the next save retries whatever fails. A key this save has just written
          // or the meta now names is live again — an index-based chunk key a chat regrew into — so it is
          // dropped from the queue rather than deleted after the save that owns it.
          const owned = checkpointOwned(server.id, plan);
          for (const key of plan.prune) prunePages.add(key);
          for (const key of owned) prunePages.delete(key);
          await afterSaveHygiene(server.id, owned);
        }),
        apply: async (event, replayed) => {
          if (connections.get(server.id) !== conn) return;
          if (event.type === 'sync.hint') {
            if (event.chat_id && get().runtime[server.id]?.chats[event.chat_id]) {
              if (!await get().loadMessages(server.id, event.chat_id)) throw Error('History unavailable');
              await get().loadTask(server.id, event.chat_id, true);
            } else { await get().loadProjects(server.id); }
          } else { handleEvent(server.id, event, replayed); }
        },
        fetch: () => {
          const current = get().servers.find(s => s.id === server.id);
          return current ? api(current, '/api/sync/snapshot') : Promise.reject(Error('Bot removed'));
        },
        applySnapshot: async (snapshot) => {
          if (connections.get(server.id) !== conn) throw Error('Connection replaced');
          const previous = get().runtime[server.id];
          if (!previous) throw Error('Bot removed');
          streamed.flush(); // a resync never lands under an older copy of a reply that is still waiting
          patch(server.id, (rt) => ({ ...mergeSnapshot(rt, snapshot), loaded: {}, tasks: {},
            projects: snapshot.projects ? readSnapshot(snapshot.projects) : rt.projects }));
          for (const id of Object.keys(previous.chats)) if (!snapshot.chats.some((c) => c.id === id)) {
            await cacheRemove(`msgs:${server.id}:${id}`);
          }
          const current = get().runtime[server.id];
          const visible = get().visibleChat;
          const ids = new Set([...Object.keys(previous.messages), ...(visible?.serverId === server.id ? [visible.chatId] : [])]);
          for (const id of ids) if (current?.chats[id]) {
            if (!await get().loadMessages(server.id, id)) throw Error('History unavailable');
            await get().loadTask(server.id, id, true);
          }
        },
        view: (sync) => {
          if (connections.get(server.id) !== conn) return;
          patch(server.id, () => ({ sync }));
          if (sync.phase === 'idle' && get().runtime[server.id]?.status === 'online') flushOutbox(server.id);
        },
      },
      onStatus: (status, why) => {
        streamed.flush(); // dropped, reconnecting or signed out: what arrived before that is shown and saved first
        patch(server.id, () => ({ status }));
        note(server.id, status, why);
        if (status !== 'online') { sendPaused.add(server.id); phoneDisconnect(server.id); }
      },
      onDetail: (detail) => patch(server.id, (s) => ({ conn: { ...s.conn, ...detail } })),
      onRecovering: (on) => {
        patch(server.id, (s) => ({ conn: { ...s.conn, recovering: on } }));
        if (on) note(server.id, 'recovering');
      },
      onServer: async (updated) => {
        if (connections.get(server.id) !== conn || !get().servers.some(s => s.id === server.id)) return;
        set(state => ({ servers: state.servers.map(s => s.id === server.id ? updated : s) }));
        note(server.id, 'address-changed');
        await persist();
        // Its other bots are at the same new address.
        const shared = Object.fromEntries(Object.entries(updated).filter(([k]) => SHARED_FIELDS.has(k)));
        for (const child of get().servers.filter((s) => s.parent === server.id)) await get().updateServer(child.id, shared, true);
      },
    });
    connections.set(server.id, conn);
    conn.open();
  };

  /** The latest pet request per bot. */
  const petLoads = new Map<string, number>();
  const inboxLoads = new Map<string, number>();

  /** Load what this phone remembers about a bot, so it opens instantly and works offline. */
  const hydrateServer = async (serverId: string) => {
    const [chats, inbox, outbox, pet, projects, checkpoint] = await Promise.all([
      cacheGet<Record<string, Chat>>(`chats:${serverId}`, {}),
      cacheGet<InboxItem[]>(`inbox:${serverId}`, []),
      cacheGet<OutboxEntry[]>(`outbox:${serverId}`, []),
      cacheGet<PetSheet | null>(`pet:${serverId}`, null),
      cacheGet<ProjectSnapshot | undefined>(`projects:${serverId}`, undefined),
      loadCheckpoint(serverId, cacheGet),
    ]);
    if (checkpoint?.cursor?.scope && checkpoint.state && get().runtime[serverId]?.status !== 'online') {
      replayCursors.set(serverId, checkpoint.cursor);
      patch(serverId, () => checkpoint.state);
    }
    if (checkpoint?.cursor?.scope && checkpoint.state) {
      // The load succeeded, so the records it names are the only ones this checkpoint can restore: clear
      // out what a previous build or an interrupted prune left behind, once, now. A v3 checkpoint names
      // none of the v2 records, so the whole old layout is swept with them.
      void sweepPageRecords(serverId, checkpoint.keys ?? []);
      if (checkpoint.legacy) legacyRecords.set(serverId, checkpoint.keys ?? []);
      // A complete v3 restore is, by definition, what is already on the disk: adopting it as the last
      // saved state means the next save writes only what changed, instead of the whole history once per
      // launch. A truncated restore is not adopted, so its chats are written again.
      if (checkpoint.complete && !checkpoint.legacy && get().runtime[serverId]?.status !== 'online') {
        checkpointSaved.set(serverId, savedRefsOf(serverId, checkpoint.state, checkpoint.layout));
      }
    }
    const acknowledged = new Set(Object.values(checkpoint?.state?.messages ?? {}).flat()
      .filter((m) => !isLocal(m)).map((m) => m.meta?.client_id).filter(Boolean));
    const safeOutbox = outbox.filter((entry) => !acknowledged.has(entry.client_id));
    patch(serverId, (s) => {
      const messages = { ...s.messages };
      for (const entry of safeOutbox) {
        messages[entry.chat_id] = mergeMessages(messages[entry.chat_id] ?? [], [localMessage(entry)]);
      }
      const cachedInbox: Record<string, InboxItem> = {};
      for (const item of inbox) cachedInbox[item.id] = item;
      const live = Object.keys(s.inbox).length > 0;
      return {
        // A live hello may already have arrived; the server's view always wins.
        chats: Object.keys(s.chats).length ? s.chats : chats,
        inbox: live ? s.inbox : cachedInbox,
        pending: live ? s.pending : inbox.filter((i) => i.status === 'pending').length,
        outbox: [...s.outbox, ...safeOutbox.filter((o) => !s.outbox.some((x) => x.client_id === o.client_id))],
        messages,
        pet: s.pet === undefined ? pet : s.pet,
        projects: s.projects === undefined ? (projects ? readSnapshot(projects) : undefined) : s.projects,
      };
    });
  };

  return {
    ready: false,
    servers: [],
    runtime: {},
    selection: {},
    toasts: [],
    foreground: true,
    locked: false,
    covered: false,
    covers: {},
    localRead: {},
    network: true,
    drafts: {},
    draftFiles: {},
    replyTo: {},

    init: async () => {
      if (get().ready) return;
      const servers = await getJSON<Server[]>(SERVERS_KEY, []);
      const selection = await getJSON<Selection>(SELECTION_KEY, {});
      const drafts = await cacheGet<Record<string, string>>('drafts', {});
      const draftFiles = await cacheGet<Record<string, DraftFile[]>>('draftFiles', {});
      const replyTo = await cacheGet<Record<string, ReplyRef>>('replyTo', {});
      const runtime: Record<string, ServerState> = {};
      for (const s of servers) runtime[s.id] = emptyRuntime();
      set({ servers, runtime, drafts, draftFiles, replyTo, selection: selection.serverId ? selection : { serverId: servers[0]?.id }, ready: true });
      await Promise.all(servers.map((s) => hydrateServer(s.id)));
      servers.forEach(connect);
    },

    addServer: async (server) => {
      const replaced = get().servers.find((s) => s.id === server.id);
      const others = get().servers.filter((s) => s.id !== server.id);
      set((state) => ({
        servers: [...others, server],
        runtime: { ...state.runtime, [server.id]: state.runtime[server.id] ?? emptyRuntime() },
        selection: { serverId: server.id, chatId: 'general' },
      }));
      await persist();
      await setJSON(SELECTION_KEY, get().selection);
      connect(server);
      if (replaced) {
        // Pairing again issues a new token and device id (a browser QR pair replaces the entry), and a server's
        // other bots reach it the same way: without this they keep the dead token and read as "Signed out".
        const shared = Object.fromEntries(Object.entries(server).filter(([k]) => SHARED_FIELDS.has(k)));
        for (const child of get().servers.filter((s) => s.parent === server.id)) await get().updateServer(child.id, shared, true);
      }
    },

    updateServer: async (serverId, change, reconnect = false) => {
      const current = get().servers.find((s) => s.id === serverId);
      if (!current) return;
      const updated = { ...current, ...change };
      // A server's other bots reach it the same way: they follow its address, token and key.
      const shared = Object.fromEntries(Object.entries(change).filter(([k]) => SHARED_FIELDS.has(k)));
      const children = Object.keys(shared).length ? get().servers.filter((s) => s.parent === serverId) : [];
      const following = children.map((c) => ({ ...c, ...shared }));
      set((state) => ({ servers: state.servers.map((s) => (s.id === serverId ? updated
        : following.find((f) => f.id === s.id) ?? s)) }));
      await persist();
      for (const s of [updated, ...following]) {
        if (reconnect) connect(s);
        else connections.get(s.id)?.setServer(s);
      }
    },

    syncBots: async (serverId, bots) => {
      const main = get().servers.find((s) => s.id === serverId);
      if (!main || main.parent) return;
      const existing = get().servers.filter((s) => s.parent === serverId);
      const wanted = bots.filter((b) => b && typeof b.name === 'string' && b.name);
      for (const old of existing) {
        if (!wanted.some((b) => b.name === old.profile)) await get().removeServer(old.id, false);
      }
      const added: Server[] = [];
      set((state) => {
        let servers = state.servers;
        const runtime = { ...state.runtime };
        for (const b of wanted) {
          const id = `${serverId}~${b.name}`;
          const bot: Bot = { name: b.name, title: b.title || b.name, description: b.description || '' };
          if (typeof b.served === 'boolean') bot.served = b.served;
          const have = servers.find((s) => s.id === id);
          if (have) {
            if (JSON.stringify(have.bot) !== JSON.stringify(bot)) servers = servers.map((s) => (s.id === id ? { ...s, bot } : s));
            continue;
          }
          const child: Server = { id, url: main.url, token: main.token, deviceId: main.deviceId, bot, addedAt: Date.now(),
            fingerprint: main.fingerprint, wsAuth: main.wsAuth, profile: b.name, parent: serverId };
          // Right after its server and that server's other bots, so a server's bots stay together.
          const at = servers.reduce((last, s, i) => (s.id === serverId || s.parent === serverId ? i : last), -1);
          servers = [...servers.slice(0, at + 1), child, ...servers.slice(at + 1)];
          runtime[id] = runtime[id] ?? emptyRuntime();
          added.push(child);
        }
        return { servers, runtime };
      });
      await persist();
      for (const child of added) {
        await hydrateServer(child.id);
        connect(child);
      }
    },

    removeServer: async (serverId, unpair = true) => {
      const server = get().servers.find((s) => s.id === serverId);
      // A server's other bots go with it; removing one of them never unpairs the phone from the server.
      for (const child of get().servers.filter((s) => s.parent === serverId)) await get().removeServer(child.id, false);
      if (server?.parent) unpair = false;
      streamed.flush();
      // Nothing here should survive: the checkpoint is deleted a few lines down, so a last save would
      // only write records this removal is about to erase.
      connections.get(serverId)?.close(false);
      connections.delete(serverId);
      replayCursors.delete(serverId);
      // Hygiene work owed for a bot that is being erased: a later save for another bot must not write a
      // retirement marker for it, nor delete a page record a re-pairing writes under the same id.
      retirePending.delete(serverId);
      for (const key of [...prunePages]) if (key.startsWith(`replay:${serverId}:`)) prunePages.delete(key);
      // The whole-state record by its exact key, then this bot's own namespace: a bare prefix would also take
      // a sibling whose id starts with this one (`main` and `main2`).
      await cacheDeleteStrict(`replay:${serverId}`).catch(() => {});
      await cacheRemove(`replay:${serverId}:`);
      // This bot starts over if it is paired again in this launch: the checkpoint those refs describe is
      // gone, so the next save must write everything rather than diff against it; the launch-time sweep
      // is a launch job per bot and has to run for the new pairing, not stay marked as done; and a save
      // still in flight belongs to the old life, so nothing new waits on it.
      checkpointSaved.delete(serverId);
      sweptPages.delete(serverId);
      legacyRecords.delete(serverId);
      saveChains.delete(serverId);
      latestSave.delete(serverId);
      retired.delete(serverId);
      sendChains.delete(serverId);
      sendPaused.delete(serverId);
      if (server && unpair) {
        api(server, '/api/me', { method: 'DELETE' }).catch(() => undefined);
      }
      set((state) => {
        const runtime = { ...state.runtime };
        delete runtime[serverId];
        const servers = state.servers.filter((s) => s.id !== serverId);
        const selection = state.selection.serverId === serverId ? { serverId: servers[0]?.id } : state.selection;
        const drafts = Object.fromEntries(Object.entries(state.drafts).filter(([k]) => !k.startsWith(`${serverId}:`)));
        const draftFiles = Object.fromEntries(Object.entries(state.draftFiles).filter(([k]) => !k.startsWith(`${serverId}:`)));
        const replyTo = Object.fromEntries(Object.entries(state.replyTo).filter(([k]) => !k.startsWith(`${serverId}:`)));
        const visibleChat = state.visibleChat?.serverId === serverId ? undefined : state.visibleChat;
        const localRead = Object.fromEntries(Object.entries(state.localRead).filter(([k]) => !k.startsWith(localPrefix(serverId))));
        return { servers, runtime, selection, drafts, draftFiles, replyTo, visibleChat, localRead };
      });
      for (const prefix of [`chats:${serverId}`, `inbox:${serverId}`, `outbox:${serverId}`, `msgs:${serverId}:`, `pet:${serverId}`, `projects:${serverId}`]) cacheRemove(prefix);
      await persist();
      await setJSON(SELECTION_KEY, get().selection);
    },

    select: (serverId, chatId) => {
      set({ selection: { serverId, chatId } });
      setJSON(SELECTION_KEY, { serverId, chatId });
    },

    setVisibleChat: (v) => {
      streamed.flush();
      set({ visibleChat: v });
      if (v && get().foreground) clearNotifications(v.serverId, [chatNoteTag(v.chatId)]);
    },

    focusChat: (v) => {
      const owner = ++focusOwner;
      get().setVisibleChat(v);
      return () => { if (owner === focusOwner) get().setVisibleChat(undefined); };
    },

    setLocked: (locked) => { if (get().locked !== locked) set({ locked }); },

    cover: (reason) => {
      let held = true;
      const change = (by: number) => {
        const covers = { ...get().covers };
        const count = (covers[reason] ?? 0) + by;
        if (count > 0) covers[reason] = count; else delete covers[reason];
        set({ covers, covered: Object.keys(covers).length > 0 });
      };
      change(1);
      return () => { if (!held) return; held = false; change(-1); };
    },

    setLocalRead: (serverId, chatId, position) => {
      const key = localKey(serverId, chatId);
      const { [key]: _old, ...rest } = get().localRead;
      set({ localRead: position === undefined ? rest : { ...rest, [key]: position } });
    },

    applyChat: (serverId, chat) => set((state) => {
      if (!state.servers.some((server) => server.id === serverId)) return state;
      const current = state.runtime[serverId] ?? emptyRuntime();
      // The server's copy replaces whatever this device guessed, in the same update.
      const { [localKey(serverId, chat.id)]: _guess, ...localRead } = state.localRead;
      const chats = { ...current.chats, [chat.id]: mergeChat(current.chats[chat.id], chat) };
      return { localRead, runtime: { ...state.runtime, [serverId]: { ...current, chats } } };
    }),

    setForeground: (fg) => {
      streamed.flush();
      set({ foreground: fg, ...(!fg ? { toasts: [] } : {}) });
      // The chat on screen has been read: coming back to the app takes down its reply alert.
      const open = get().visibleChat;
      if (fg && open) clearNotifications(open.serverId, [chatNoteTag(open.chatId)]);
      coordinator.setForeground(fg);
      phoneVisibility(fg);
      connections.forEach((c) => c.presence(fg));
      if (fg) connections.forEach((c) => c.ensureOpen());
    },

    setNetwork: (online) => {
      const was = get().network;
      set({ network: online });
      coordinator.setOnline(online);
      // Coming back online is the best moment to try again: don't wait out the backoff.
      if (online && !was) connections.forEach((c) => c.retryNow());
    },

    resyncNow: (serverId) => connections.get(serverId)?.resync(),

    retryNow: (serverId) => {
      void refreshNetworkNow();
      connections.get(serverId)?.retryNow();
      coordinator.retryNow();
    },

    hydrateChat: async (serverId, chatId) => {
      if (get().runtime[serverId]?.loaded[chatId]) return;
      const cached = restoredFromCache(await cacheGet<Message[]>(`msgs:${serverId}:${chatId}`, []));
      if (!cached.length) return;
      patch(serverId, (s) => {
        // Fresh server data already arrived: it supersedes the cache.
        if (s.loaded[chatId]) return {};
        return { messages: { ...s.messages, [chatId]: mergeMessages(cached, s.messages[chatId] ?? [], s.deleted[chatId] ?? []) } };
      });
    },

    loadMessages: async (serverId, chatId, older = false) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return false;
      const existing = get().runtime[serverId]?.messages[chatId] ?? [];
      // Page from the oldest message the server knows (optimistic rows have no server position).
      const oldest = existing.find((m) => !isLocal(m));
      const before = older && oldest ? (oldest.position !== undefined
        ? `&before_position=${oldest.position}` : `&before_id=${encodeURIComponent(oldest.id)}`) : '';
      try {
        const data = await api<{ messages: Message[]; deleted_ids?: string[] }>(server, `/api/chats/${encodeURIComponent(chatId)}/messages?limit=60${before}`);
        if (get().servers.find((s) => s.id === serverId) !== server) return false;
        streamed.flush(); // a reload never lands on top of an older copy of a reply that is still waiting
        patch(serverId, (s) => {
          if (s.status === 'online' && !s.chats[chatId]) return {};
          // A live delete may have arrived after this snapshot was taken. Keep both sets so a stale
          // response cannot bring it back, and reconnect can apply deletes missed while offline.
          const deleted = [...new Set([...(s.deleted[chatId] ?? []), ...(data.deleted_ids ?? [])])];
          // Rows from the cache or before a reconnect may end before this page starts, if more than a
          // page arrived meanwhile. Unless the page overlaps them (or is the whole chat), drop them and
          // let scrolling page the history in again, rather than show a silent gap.
          const current = s.messages[chatId] ?? [];
          const have = new Set(current.filter((m) => !isLocal(m)).map((m) => m.id));
          const joined = older || s.loaded[chatId] || data.messages.length < 60 || data.messages.some((m) => have.has(m.id));
          const base = joined ? current : current.filter(isLocal);
          return {
            messages: { ...s.messages, [chatId]: mergeMessages(base, data.messages, deleted, older) },
            deleted: { ...s.deleted, [chatId]: deleted },
            loaded: { ...s.loaded, [chatId]: true },
          };
        });
        return true;
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) connections.get(serverId)?.checkSignIn();
        return false;
      }
    },

    loadPet: async (serverId) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return;
      const load = (petLoads.get(serverId) ?? 0) + 1;
      petLoads.set(serverId, load);
      let pet: PetSheet | null = null;
      if (get().runtime[serverId]?.info?.features?.pets) {
        try {
          pet = (await api<{ pet: PetSheet | null }>(server, '/api/pet')).pet;
        } catch {
          return; // offline: keep the face we have
        }
      }
      // Answers can arrive out of order: only the latest request's may show, or be remembered.
      if (petLoads.get(serverId) !== load) return;
      patch(serverId, () => ({ pet }));
      cacheSet(`pet:${serverId}`, pet);
    },

    loadTask: async (serverId, chatId, force = false) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server || !chatId) return;
      if (!get().runtime[serverId]?.info?.features?.task_activity) return;
      const key = `${serverId}:${chatId}`;
      const last = taskLoads.get(key) ?? 0;
      if (!force && Date.now() - last < 2000) return;
      taskLoads.set(key, Date.now());
      try {
        const data = await api<{ available?: boolean; snapshot: TaskSnapshot | null; capabilities?: TaskCapabilities }>(
          server, `/api/task?chat=${encodeURIComponent(chatId)}`);
        if (get().servers.find((s) => s.id === serverId) !== server) return;
        patch(serverId, (s) => {
          if (!data?.snapshot) return {};
          const tasks = { ...s.tasks, [chatId]: applySnapshot(s.tasks[chatId], data.snapshot) };
          return { tasks, taskCaps: data.capabilities ?? s.taskCaps };
        });
      } catch {
        // Offline or an older server without the route: keep what live events gave us; the sheet labels it.
      }
    },

    loadInbox: async (serverId) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return;
      const load = (inboxLoads.get(serverId) ?? 0) + 1;
      inboxLoads.set(serverId, load);
      const before = get().runtime[serverId]?.inbox;
      try {
        const data = await api<{ items: InboxItem[]; pending: number }>(server, '/api/inbox');
        if (inboxLoads.get(serverId) !== load || get().servers.find((s) => s.id === serverId) !== server) return;
        const inbox: Record<string, InboxItem> = {};
        for (const item of data.items) inbox[item.id] = item;
        patch(serverId, (s) => {
          // A question may have arrived or been answered while the HTTP snapshot was on its way.
          // Keep precisely those live changes, including equal-timestamp transitions.
          for (const [id, item] of Object.entries(s.inbox)) if (before?.[id] !== item) inbox[id] = item;
          return { inbox, pending: Object.values(inbox).filter((item) => item.status === 'pending' && item.kind !== 'result').length };
        });
        // Catches cards handled while the app was closed, once it reconnects.
        clearNotifications(serverId, handledNoteTags(data.items));
      } catch {
        // offline: keep what we have
      }
    },

    sendMessage: async (serverId, chatId, text, opts) => {
      const o: SendOptions = typeof opts === 'string' ? { retryClientId: opts } : opts ?? {};
      const retryClientId = o.retryClientId;
      const server = get().servers.find((s) => s.id === serverId);
      if (!server || (!text.trim() && !o.attachments?.length && !retryClientId)) return;
      if (retryClientId && get().runtime[serverId]?.messages[chatId]?.some((m) =>
        !isLocal(m) && m.meta?.client_id === retryClientId)) return;
      // A retry reuses the original id so the server can tell it already has the message.
      const clientId = retryClientId ?? o.clientId ?? `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
      // Approval commands (/approve, /yolo, /approvals) must never wait in the offline outbox or travel unsigned.
      if (needsSignature(text)) {
        if (!get().network || get().runtime[serverId]?.status !== 'online') throw new ApiError('Reconnect, then send it again.', 0);
        const data = await signedApi<{ message: Message }>(server, 'POST', `/api/chats/${encodeURIComponent(chatId)}/messages`,
          { text: text.trim(), client_id: clientId });
        if (get().servers.some((s) => s.id === serverId)) upsertMessage(serverId, chatId, data.message);
        return;
      }
      // Hands-free turns belong to this live session. They never enter the durable offline outbox.
      if (o.liveOnly) {
        if (!get().network || get().runtime[serverId]?.status !== 'online') throw new ApiError('Reconnect, then speak again.', 0);
        try {
          const data = await api<{ message: Message }>(server, `/api/chats/${encodeURIComponent(chatId)}/messages`,
            { method: 'POST', body: JSON.stringify({ text: text.trim(), client_id: clientId }), timeoutMs: 65000 });
          if (get().servers.some((s) => s.id === serverId)) upsertMessage(serverId, chatId, data.message);
        } catch (error) {
          if (!get().runtime[serverId]?.messages[chatId]?.some((m) => m.meta?.client_id === clientId && !isLocal(m))) throw error;
        }
        return;
      }
      const existing = get().runtime[serverId]?.outbox.find((x) => x.client_id === clientId);
      const entry: OutboxEntry = existing ? { ...existing, failed: false, failure: undefined }
        : { client_id: clientId, chat_id: chatId, text: text.trim(), created_at: Date.now() / 1000,
          ...(o.attachments?.length ? { attachments: o.attachments } : {}), ...(o.replyTo ? { reply_to: o.replyTo } : {}) };
      updateOutbox(serverId, (o) => [...o.filter((x) => x.client_id !== clientId), entry]);
      upsertMessage(serverId, chatId, { ...localMessage(entry), status: get().runtime[serverId]?.status === 'online' ? 'pending' : 'queued' });
      if (PERF_ON && !retryClientId) perfMessageSent(`${serverId}:${chatId}`);
      if (PERF_ON) perfSendStage(clientId, 'outbox', { retry: !!retryClientId, online: get().runtime[serverId]?.status === 'online' });
      if (retryClientId) sendPaused.delete(serverId);
      o.onAdmitted?.();
      await enqueue(serverId, entry);
    },

    discardMessage: (serverId, chatId, clientId) => {
      updateOutbox(serverId, (o) => o.filter((x) => x.client_id !== clientId));
      patch(serverId, (s) => ({
        messages: { ...s.messages, [chatId]: (s.messages[chatId] ?? []).filter((m) => !(m.id === clientId && isLocal(m))) },
      }));
    },

    updateDraftFiles: (serverId, chatId, fn) => {
      const key = draftKey(serverId, chatId);
      set((state) => {
        const next = fn(state.draftFiles[key] ?? []);
        const draftFiles = { ...state.draftFiles };
        if (next.length) draftFiles[key] = next;
        else delete draftFiles[key];
        return { draftFiles };
      });
    },

    setReplyTo: (serverId, chatId, ref) => {
      const key = draftKey(serverId, chatId);
      set((state) => {
        const replyTo = { ...state.replyTo };
        if (ref) replyTo[key] = ref;
        else delete replyTo[key];
        return { replyTo };
      });
    },

    setDraft: (serverId, chatId, text) => {
      const key = draftKey(serverId, chatId);
      if ((get().drafts[key] ?? '') === text) return;
      set((state) => {
        const drafts = { ...state.drafts };
        if (text) drafts[key] = text;
        else delete drafts[key];
        return { drafts };
      });
    },

    respond: async (serverId, itemId, reply) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return;
      try {
        const path = `/api/inbox/${itemId}/respond`;
        const approval = get().runtime[serverId]?.inbox[itemId]?.kind === 'approval';
        const data = approval && reply.choice !== 'deny'
          ? await signedApi<{ item: InboxItem }>(server, 'POST', path, reply)
          : await api<{ item: InboxItem }>(server, path, { method: 'POST', body: JSON.stringify(reply) });
        patch(serverId, (s) => ({ inbox: { ...s.inbox, [itemId]: data.item } }));
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          get().loadInbox(serverId);
          toast({ serverId, title: 'Already answered', body: 'That request expired or was answered on another device.' });
        } else {
          // Never queued: an approval must not fire later, after the moment has passed.
          toast({ serverId, title: "Couldn't send", body: (e as Error).message });
        }
      }
    },

    createChat: async (serverId, title) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return undefined;
      const data = await api<{ chat: Chat }>(server, '/api/chats', { method: 'POST', body: JSON.stringify({ title }) });
      patch(serverId, (s) => ({ chats: { ...s.chats, [data.chat.id]: mergeChat(s.chats[data.chat.id], data.chat) }, loaded: { ...s.loaded, [data.chat.id]: true } }));
      return data.chat;
    },

    upsertChat: (serverId, chat) => {
      // Like every other copy of a chat from the server: marks it did not carry are kept, not wiped (see mergeChat).
      patch(serverId, (s) => ({ chats: { ...s.chats, [chat.id]: mergeChat(s.chats[chat.id], chat) }, loaded: { ...s.loaded, [chat.id]: false } }));
    },

    renameChat: async (serverId, chatId, title) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return;
      const data = await api<{ chat: Chat }>(server, `/api/chats/${encodeURIComponent(chatId)}`, {
        method: 'PATCH', body: JSON.stringify({ title }),
      });
      patch(serverId, (s) => ({ chats: { ...s.chats, [chatId]: mergeChat(s.chats[chatId], data.chat) } }));
    },

    deleteChat: async (serverId, chatId) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server) return;
      await api(server, `/api/chats/${encodeURIComponent(chatId)}`, { method: 'DELETE' });
      streamed.flush();
      forgetChat(serverId, chatId);
    },

    loadProjects: async (serverId) => {
      const server = get().servers.find((s) => s.id === serverId);
      if (!server || !get().runtime[serverId]?.info?.features?.projects) return;
      const snapshot = get().runtime[serverId]?.projects;
      const load = (projectLoads.get(serverId) ?? 0) + 1;
      projectLoads.set(serverId, load);
      try {
        const data = await api<{ projects: unknown }>(server, '/api/projects');
        if (projectLoads.get(serverId) === load) setProjects(serverId, readSnapshot(data.projects), { server, snapshot });
      } catch {
        // Keep the cached structure; the next hello or project.sync repairs it.
      }
    },

    createProject: async (serverId, name) => {
      const server = projectServer(serverId);
      const snapshot = get().runtime[serverId]?.projects;
      const data = await signedApi<{ project: Project; projects?: unknown }>(server, 'POST', '/api/projects',
        { name, client_id: requestId('create') }).catch((e) => { throw projectFailure(serverId, e, { server, snapshot }); });
      if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot });
      return data.project;
    },

    renameProject: async (serverId, projectId, name) => {
      const server = projectServer(serverId);
      const previous = get().runtime[serverId]?.projects;
      const project = previous?.projects.find((p) => p.id === projectId);
      if (!previous || !project) throw new Error('This project is no longer here.');
      const optimistic = { ...previous,
        projects: previous.projects.map((p) => (p.id === projectId ? { ...p, name } : p)) };
      setProjects(serverId, optimistic);
      try {
        const data = await signedApi<{ projects?: unknown }>(server, 'PATCH',
          `/api/projects/${encodeURIComponent(projectId)}`,
          { name, revision: project.revision, client_id: requestId('rename') });
        if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot: optimistic });
        return true;
      } catch (e) {
        setProjects(serverId, previous, { server, snapshot: optimistic });
        throw projectFailure(serverId, e, { server, snapshot: previous });
      }
    },

    setProjectArchived: async (serverId, projectId, archived) => {
      const server = projectServer(serverId);
      const previous = get().runtime[serverId]?.projects;
      const project = previous?.projects.find((p) => p.id === projectId);
      if (!previous || !project) throw new Error('This project is no longer here.');
      const optimistic = { ...previous,
        projects: previous.projects.map((p) => (p.id === projectId ? { ...p, archived } : p)) };
      setProjects(serverId, optimistic);
      try {
        const data = await signedApi<{ projects?: unknown }>(server, 'PATCH',
          `/api/projects/${encodeURIComponent(projectId)}`,
          { archived, revision: project.revision, client_id: requestId(archived ? 'archive' : 'restore') });
        if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot: optimistic });
        return true;
      } catch (e) {
        setProjects(serverId, previous, { server, snapshot: optimistic });
        throw projectFailure(serverId, e, { server, snapshot: previous });
      }
    },

    reorderProjects: async (serverId, ids) => {
      const server = projectServer(serverId);
      const previous = get().runtime[serverId]?.projects;
      if (!previous) throw new Error('Projects are not loaded yet.');
      const optimistic = applyOrder(previous, ids);
      setProjects(serverId, optimistic);
      try {
        const data = await signedApi<{ projects?: unknown }>(server, 'PUT', '/api/projects/order',
          { ids, layout_revision: previous.layout_revision, client_id: requestId('order') });
        if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot: optimistic });
        return true;
      } catch (e) {
        setProjects(serverId, previous, { server, snapshot: optimistic });
        throw projectFailure(serverId, e, { server, snapshot: previous });
      }
    },

    deleteProject: async (serverId, projectId) => {
      const server = projectServer(serverId);
      const previous = get().runtime[serverId]?.projects;
      const project = previous?.projects.find((p) => p.id === projectId);
      if (!previous || !project) throw new Error('This project is no longer here.');
      const optimistic = { ...previous, projects: previous.projects.filter((p) => p.id !== projectId),
        threads: previous.threads.filter((t) => t.project_id !== projectId) };
      setProjects(serverId, optimistic);
      try {
        const data = await signedApi<{ projects?: unknown }>(server, 'DELETE',
          `/api/projects/${encodeURIComponent(projectId)}`,
          { revision: project.revision, client_id: requestId('delete') });
        if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot: optimistic });
        return true;
      } catch (e) {
        setProjects(serverId, previous, { server, snapshot: optimistic });
        throw projectFailure(serverId, e, { server, snapshot: previous });
      }
    },

    moveChatToProject: async (serverId, chatId, projectId) => {
      const server = projectServer(serverId);
      const previous = get().runtime[serverId]?.projects ?? EMPTY_PROJECTS;
      const target = projectId ? previous.projects.find((p) => p.id === projectId) : undefined;
      if (projectId && !target) throw new Error('That project is no longer here.');
      if (target?.archived) throw new Error('Restore this project before moving a chat into it.');
      const thread = previous.threads.find((t) => t.chat_id === chatId);
      if ((thread?.project_id ?? null) === projectId) return true;
      const source = thread ? previous.projects.find((p) => p.id === thread.project_id) : undefined;
      // Optimistic place at the end; the server's snapshot replaces this immediately on success.
      const position = Math.max(0, ...previous.threads.filter((t) => t.project_id === projectId).map((t) => t.position)) + 1000;
      const optimistic = { ...previous,
        threads: [...previous.threads.filter((t) => t.chat_id !== chatId),
          ...(projectId ? [{ chat_id: chatId, project_id: projectId, position }] : [])] };
      setProjects(serverId, optimistic);
      try {
        const data = projectId
          ? await signedApi<{ projects?: unknown }>(server, 'POST',
            `/api/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}`,
            { revision: target!.revision, ...(source ? { from_project_id: source.id, from_revision: source.revision } : {}),
              client_id: requestId('move') })
          : await signedApi<{ projects?: unknown }>(server, 'DELETE',
            `/api/projects/${encodeURIComponent(source!.id)}/chats/${encodeURIComponent(chatId)}`,
            { revision: source!.revision, client_id: requestId('remove') });
        if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot: optimistic });
        return true;
      } catch (e) {
        setProjects(serverId, previous, { server, snapshot: optimistic });
        throw projectFailure(serverId, e, { server, snapshot: previous });
      }
    },

    createChatInProject: async (serverId, projectId, title) => {
      const server = projectServer(serverId);
      const snapshot = get().runtime[serverId]?.projects;
      const project = get().runtime[serverId]?.projects?.projects.find((p) => p.id === projectId);
      if (!project) throw new Error('This project is no longer here.');
      if (project.archived) throw new Error('Restore this project before starting a chat in it.');
      const data = await signedApi<{ chat: Chat; projects?: unknown }>(server, 'POST',
        `/api/projects/${encodeURIComponent(projectId)}/chats`,
        { ...(title ? { title } : {}), revision: project.revision, client_id: requestId('chat') })
        .catch((e) => { throw projectFailure(serverId, e, { server, snapshot }); });
      if (data.projects) setProjects(serverId, readSnapshot(data.projects), { server, snapshot });
      if (get().servers.find((s) => s.id === serverId) !== server) return undefined;
      patch(serverId, (s) => ({ chats: { ...s.chats, [data.chat.id]: mergeChat(s.chats[data.chat.id], data.chat) },
        loaded: { ...s.loaded, [data.chat.id]: true } }));
      return data.chat;
    },

    toast,

    dismissToast: (id) => set((state) => ({ toasts: state.toasts.filter((t) => t.id !== id) })),

    clearCache: async () => {
      for (const prefix of ['msgs:', 'chats:', 'inbox:', 'projects:', 'replay:']) await cacheRemove(prefix);
    },
  };
});

type ConnCallbacks = {
  onEvent: (ev: any, replayed?: boolean) => void;
  sync: Omit<SyncHost, 'disconnect'>;
  onStatus: (s: ConnStatus, why?: string) => void;
  onDetail: (d: Partial<ConnDetail>) => void;
  onRecovering: (on: boolean) => void;
  onServer: (server: Server) => Promise<void>;
};

/** One WebSocket per paired server, with reconnect, backoff and (on Android) address recovery. */
class Connection {
  private ws?: WebSocket;
  private closed = false;
  /** Proven signed out (several rejections in a row). Not the same as closed: a later check can undo it. */
  private signedOut = false;
  private checking = false;
  private attempt = 0;
  private timer?: ReturnType<typeof setTimeout>;
  private pingTimer?: ReturnType<typeof setInterval>;
  private pongTimer?: ReturnType<typeof setTimeout>;
  private awaitingPong = false;
  private visible = true;
  private sync: SyncSession;
  private replay = false;

  constructor(private server: Server, private coordinator: RecoveryCoordinator, private cb: ConnCallbacks) {
    this.sync = new SyncSession({ ...cb.sync, disconnect: () => {
      const ws = this.ws; this.ws = undefined; ws?.close();
      if (!this.closed) { this.cb.onStatus('offline', 'catch-up interrupted'); this.retry('catch-up interrupted'); }
    } }, (frame) => this.send(frame));
    coordinator.join(server.id, {
      server: () => this.server,
      recovering: (on) => cb.onRecovering(on),
      recovered: (updated) => this.adopt(updated),
    });
  }

  private get recovers() {
    return Platform.OS === 'android' && !!this.server.recovery;
  }

  open() {
    if (this.closed) return;
    this.signedOut = false;
    this.sync.closed();
    // A quick tunnel gets a new address when the server restarts: look for one straight away.
    if (this.recovers && this.attempt === 0) this.coordinator.want(this.server.id);
    this.cb.onStatus('connecting');
    this.cb.onDetail({ nextRetryAt: undefined });
    let ws: WebSocket;
    try {
      ws = new WebSocket(wsUrl(this.server));
    } catch {
      this.retry('could not open a connection');
      return;
    }
    this.ws = ws;
    ws.onopen = () => {
      this.attempt = 0;
      this.signedOut = false; // a socket that opens proves the pairing works
      if (this.server.wsAuth) this.send({ type: 'auth', token: this.server.token });
      this.presence(this.visible);
      clearInterval(this.pingTimer);
      this.pingTimer = setInterval(() => this.send({ type: 'ping', t: Date.now() }), 20000);
    };
    ws.onmessage = (e) => {
      try {
        const event = JSON.parse(String(e.data));
        if (event.type === 'pong') {
          this.awaitingPong = false;
          clearTimeout(this.pongTimer);
        }
        if (event.type === 'hello') {
          this.coordinator.satisfied(this.server.id);
          this.cb.onDetail({ lastError: undefined });
        }
        if (this.ws !== ws) return;
        if (event.type === 'hello') this.replay = event.features?.event_replay === true;
        if (this.replay) void this.sync.receive(event);
        else { this.cb.onEvent(event); if (event.type === 'hello') this.cb.sync.view({ phase: 'unsupported', caught: 0 }); }
        if (event.type === 'hello' && Platform.OS === 'android' && !this.server.recovery) this.enrollRecovery();
      } catch {
        // ignore malformed frames
      }
    };
    ws.onclose = (e) => {
      clearInterval(this.pingTimer);
      clearTimeout(this.pongTimer);
      if (this.ws !== ws) return;
      this.ws = undefined;
      // A burst this session applied but has not saved is written before the session is given up, since
      // closed() drops the pending mark. The flush starts here and the rest of this handler stays
      // synchronous, so nothing that waits on a drop is delayed; only a socket that reopens at once
      // (a role change) waits for it, and cannot start over the top of a save still in flight.
      const flushed = this.sync.end();
      if (this.closed) return;
      // The server rejects the upgrade with 401 when this device was unpaired.
      // One rejection after sleep is not proof: check again a few times before saying "Signed out".
      if (e.code === 1008 || e.code === 4401) {
        if (this.signedOut) return;
        this.cb.onStatus('offline', 'sign-in rejected, checking');
        void this.confirmSignedOut('device removed');
        this.retry('sign-in rejected');
        return;
      }
      if (e.code === 4000) {
        // An owner changed this phone's role: reconnect at once to load what it can see now.
        this.cb.onStatus('connecting', 'role changed');
        void flushed.then(() => this.open());
        return;
      }
      this.cb.onStatus('offline');
      this.retry(e.code && e.code !== 1006 ? `closed (${e.code})` : 'connection lost');
    };
    ws.onerror = () => undefined;
  }

  private retry(why: string) {
    if (this.signedOut) return;
    clearTimeout(this.timer);
    const cap = this.visible ? 10000 : 30000;
    const delay = Math.min(cap, 1000 * 2 ** this.attempt) * (0.7 + Math.random() * 0.6);
    this.attempt += 1;
    this.cb.onDetail({ lastError: why, nextRetryAt: Date.now() + delay });
    if (this.recovers) this.coordinator.want(this.server.id);
    if (this.attempt > 1) this.probeAuth();
    this.timer = setTimeout(() => this.open(), delay);
  }

  /** Keep this connection's copy of the server current (a new token, a pinned key). */
  setServer(server: Server) {
    this.server = server;
  }

  private async probeAuth() {
    const before = this.server;
    try {
      await api(before, '/api/me');
      // Reachable and paired, yet the socket won't open: an older server that wants the token in the URL.
      if (before.wsAuth) {
        const info = await api<{ protocol?: number }>(before, '/api/info');
        if ((info.protocol ?? 1) < 2 && this.server === before) {
          this.server = { ...before, wsAuth: false };
          await this.cb.onServer(this.server);
        }
      }
    } catch (e) {
      if (this.closed || this.server !== before) return;
      if (e instanceof ApiError && e.status === 401) {
        void this.confirmSignedOut('token rejected');
      } else if (this.recovers) {
        this.coordinator.want(this.server.id);
      }
    }
  }

  private async askMe(server: Server): Promise<AuthAnswer> {
    try {
      await api(server, '/api/me');
      return 'fine';
    } catch (e) {
      // Only a real 401 counts as a rejection; a network error proves nothing about the pairing.
      return e instanceof ApiError && e.status === 401 ? 'rejected' : 'fine';
    }
  }

  /** Says "Signed out" only when every one of several checks is rejected; otherwise keeps retrying. */
  private async confirmSignedOut(why: string) {
    if (this.checking || this.signedOut) return;
    this.checking = true;
    const before = this.server;
    // Any socket at all (even one still connecting) means a normal reconnect is under way: not signed out.
    const stillWanted = () => !this.closed && this.server === before && !this.ws;
    try {
      const sure = await confirmRejected(() => this.askMe(before), AUTH_RECHECK_DELAYS_MS, pause, stillWanted);
      if (!sure) return;
      this.signedOut = true;
      clearTimeout(this.timer);
      this.cb.onStatus('unauthorized', why);
    } finally {
      this.checking = false;
    }
  }

  /** A request on its own got a 401 (loading a chat, say). Treat it as a hint to re-check, never as proof. */
  checkSignIn() {
    void this.confirmSignedOut('token rejected');
  }

  /** On reopening or "Try now" while signed out: one fresh look, and a normal connect if it is fine after all. */
  private async recheckSignedOut() {
    if (this.checking) return;
    this.checking = true;
    const before = this.server;
    try {
      if ((await this.askMe(before)) === 'fine' && this.signedOut && !this.closed && this.server === before) {
        this.attempt = 0;
        this.open();
      }
    } finally {
      this.checking = false;
    }
  }

  private async enrollRecovery() {
    try {
      const result = await api<{ recovery: Server['recovery'] }>(this.server, '/api/connection');
      if (this.closed || !result.recovery) return;
      this.server = { ...this.server, recovery: result.recovery };
      await this.cb.onServer(this.server);
    } catch { /* Older or direct-only servers have no recovery endpoint. */ }
  }

  /** Switch to a verified new address and reconnect there at once. */
  private async adopt(updated: Server) {
    if (this.closed) return;
    this.server = updated;
    await this.cb.onServer(updated);
    if (this.closed) return;
    clearTimeout(this.timer);
    const old = this.ws;
    this.ws = undefined;
    old?.close();
    this.attempt = 0;
    this.open();
  }

  /** Back in the foreground: make sure the socket is really alive, not just open on paper. */
  ensureOpen() {
    if (this.closed) return;
    if (this.signedOut) { void this.recheckSignedOut(); return; }
    if (!this.ws) {
      this.retryNow();
      return;
    }
    if (this.ws.readyState !== 1) return;
    clearTimeout(this.pongTimer);
    this.awaitingPong = true;
    this.send({ type: 'ping', t: Date.now() });
    const ws = this.ws;
    // A socket the OS silently killed while we were away never answers. Drop it and reconnect.
    this.pongTimer = setTimeout(() => {
      if (!this.awaitingPong || this.ws !== ws || this.closed) return;
      this.awaitingPong = false;
      this.ws = undefined;
      ws.close();
      this.cb.onStatus('offline', 'no answer after resume');
      this.attempt = 0;
      this.retry('no answer after resume');
    }, 4000);
  }

  /** Skip the backoff and try right away (the "Try now" button, or the network coming back). */
  retryNow() {
    if (this.closed) return;
    if (this.signedOut) { void this.recheckSignedOut(); return; }
    if (this.ws) return;
    clearTimeout(this.timer);
    this.attempt = 0;
    this.open();
  }

  resync() { this.sync.retry(); }

  send(data: unknown) {
    if (this.ws?.readyState === 1) this.ws.send(JSON.stringify(data));
  }

  presence(visible: boolean) {
    this.visible = visible;
    if (!visible) void this.sync.flush().catch(() => undefined);
    // On the way out the OS may kill the app before the queue drains, so a burst this session applied
    // but has not saved is written now. A failure blocks the session (and the next live save repairs it).
    this.send({ type: 'presence', visible });
  }

  /**
   * Give this connection up. `persist` false is for a bot being removed: its checkpoint is deleted
   * straight after, so a last save would only write records the removal erases. The returned promise
   * resolves once the burst this session still held is on disk, which is what lets a replacement wait.
   */
  close(persist = true): Promise<void> {
    phoneDisconnect(this.server.id);
    this.closed = true;
    this.coordinator.leave(this.server.id);
    clearTimeout(this.timer);
    clearTimeout(this.pongTimer);
    clearInterval(this.pingTimer);
    const ws = this.ws;
    this.ws = undefined;
    ws?.close();
    if (!persist) { this.sync.closed(); return Promise.resolve(); }
    return this.sync.end();
  }
}

const NO_MESSAGES: ServerState['messages'] = {};
const NO_DELETED: ServerState['deleted'] = {};

/**
 * A bot's state without its message lists, for screens that don't show messages: a reply streaming into any
 * chat doesn't re-render them. Everything else (chats, typing, inbox, status) still updates them.
 */
export function useServerState(serverId: string | undefined): ServerState | undefined {
  return useApp(useShallow((st) => {
    const rt = serverId ? st.runtime[serverId] : undefined;
    return rt ? { ...rt, messages: NO_MESSAGES, deleted: NO_DELETED } : undefined;
  }));
}

export function isTyping(state: ServerState | undefined, chatId: string): boolean {
  const until = state?.typing[chatId];
  return !!until && until > Date.now();
}
