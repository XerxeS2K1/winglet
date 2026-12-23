"""Winglet hub: the HTTP/WebSocket server the app talks to, plus push delivery.

Independent of Hermes internals so it can be tested on its own. The platform adapter
(``adapter.py``) owns a Hub and plugs Hermes into it through a few callbacks.

Wire protocol (JSON over one WebSocket at ``/api/ws``; the app's first frame is
``{"type": "auth", "token"}`` so the token never sits in a URL; ``?token=`` still works for older apps):

server -> app  ``{"type": "hello" | "message.new" | "message.update" | "message.delete" | "typing" |
                  "chat.update" | "chat.delete" | "inbox.new" | "inbox.update" | "system.paused" |
                  "system.job" | "pong", ...}``
app -> server  ``{"type": "message.send", "chat_id", "text", "client_id"}``,
               ``{"type": "inbox.respond", "id", "choice" | "answer"}``, ``{"type": "ping"}``
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import mimetypes
import random
import re
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, cast
from urllib.parse import quote, unquote, urlsplit

from aiohttp import WSMsgType, web

from . import checkpoints as checkpoints_api, encrypted_push, keys, live_voice, recovery, self_update, uploads, webpush
from . import local_send
from . import screen as screen_api
from .projects import ProjectConflict, ProjectError, Projects
from .event_replay import EventStream, MAX_PAYLOAD
from .handoffs import delivery_id_from_request
from .store import ROLES, Store, new_id

logger = logging.getLogger(__name__)

VERSION = "0.12.12"
# Wire protocol: bumped only for breaking changes. The app compares these to its own and asks for
# whichever side is out of date to be updated.
PROTOCOL = 2
MIN_APP_PROTOCOL = 1
HOME_CHAT_ID = "home"
HOME_TITLE = "Reports"  # what the routine-results feed is called; a chat stored as "Updates" is shown by its kind
def _key_in_use() -> web.Response:
    """A retry key finds only a job of the same kind; one that belongs to something else is refused, not answered with."""
    return _error(409, "That request key was already used for something else. Try again.")


RESTART_DELAY_SECONDS = 0.8
ROTATE_CLOSE_DELAY_SECONDS = 0.8  # same room as a restart: the new token must reach the phone before its old sockets close
# An installed update restarts the gateway only when no chat is running. Waiting is bounded: 30 minutes is long enough for
# a normal chat or hand-off to finish, and shorter than the hour after which an unconfirmed update stops blocking a new one
# and than the cron watch's life. Hermes itself refuses a restart while sessions are live (and says so only in the log of
# the detached process it starts), so after asking, the hub keeps the rollback off for a grace period and, if it is still
# running when that ends, treats the restart as not having happened.
RESTART_POLL_SECONDS = 30
RESTART_WAIT_SECONDS = 1800
RESTART_GRACE_SECONDS = 240
MAX_RESTART_TRIES = 3
SNAPSHOT_EVERY_SECONDS = 300
UPDATE_TIMEOUT_SECONDS = 30 * 60
UPDATE_CHECK_SECONDS = 10 * 60
MAX_ROUTINE_PROMPT = 8000
# Installing a skill or an MCP server that has to download and build first.
ACTION_TIMEOUT_SECONDS = 15 * 60
ACTION_POLL_SECONDS = 1.5
# What a member may use when an owner limits their tools, until the owner picks.
MEMBER_TOOLSETS = ("web", "vision", "image_gen", "tts", "todo", "clarify")
_ABILITY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CALLBACK_BASE = re.compile(r"^https?://[^\s/?#@]+(/[^\s?#]*)?$")
SIGN_IN_PAGE = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                "<meta name=color-scheme content='light dark'>"
                "<title>Winglet</title><body style='font:17px system-ui;margin:40px 24px;text-align:center'>"
                "<h2>{title}</h2><p>{body}</p>")
PUSH_DEBOUNCE_SECONDS = 0.3
MAX_TEXT = 16_000
PUSH_SUBJECT = "https://github.com/XerxeS2K1/winglet"
PAIR_FAILURES_PER_MINUTE = 10
ALIVE_CACHE_SECONDS = 2.0
MAX_ATTACHMENTS = 10
SOCKET_SEND_TIMEOUT = 2.0
UNSENT_UPLOAD_SECONDS = 24 * 3600
# A revoked file keeps this marker until the janitor removes it, so a failed delete cannot leave a link live.
REVOKED_MARKER = ".revoked"
# Agent-produced media has no message row until the next delete; keep it for a month and expire its URL.
MEDIA_KEEP_SECONDS = 30 * 86400
JANITOR_SECONDS = 3600
REPLY_EXCERPT = 280
# How long a model/choice/confirm picker stays answerable (Hermes's own slash confirmations time out
# after five minutes; the card says so when it's too late).
PICKER_SECONDS = 10 * 60
MAX_PERSONA = 20_000
EXPORT_MAX_BYTES = 20 * 1024 * 1024
EXPORT_PAGE_SIZE = 200
_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]{1,62}(_API_KEY|_KEY|_TOKEN)$")
VERIFY_FIRST = "Verify this device first: scan a new pairing code from your server or another owner's phone."
BAD_SIGNATURE = "The request's signature doesn't match this device."
# The bot (Hermes profile) a request or socket is about, from its `bot` query parameter. None is the main
# bot, the profile this gateway runs as. The parameter sits in the signed path, so it can't be swapped.
_BOT: contextvars.ContextVar = contextvars.ContextVar("winglet_hub_bot", default=None)
_BOT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
BOTS_CACHE_SECONDS = 10
_ANY_BOT = object()
BOTS_WATCH_SECONDS = 30
# petdex slugs, and the ones Hermes gives pets it hatches: one plain path segment.
_PET_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
# Thumbnails of pets not installed yet mean a petdex download each; a few at a time.
PET_THUMB_FETCHES = 3
# Where the gallery's pets come from. Petdex is what every older app means; the others are Winglet's own.
PET_SOURCES = {"petdex": "petdex", "codex": "codex-pets.net"}
# Seconds the gallery waits for petdex before answering "still loading" (the app gives up at 10).
PET_CATALOG_WAIT = 8
# Idempotency keys of recent instant pet switches (a pet already installed starts no job to hold one).
PET_CHOICES_KEPT = 100
REPLY_CONTEXT = 4000
# Raster formats only: SVG is a document that can carry script.
INLINE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp"}

InboundFn = Callable[..., Awaitable[None]]
ResolveFn = Callable[[Dict[str, Any], Any], Awaitable[bool]]


class MessageRejected(ValueError):
    """A message the server won't accept (bad attachments, reply to a missing message, ...)."""


class Forbidden(PermissionError):
    """The device is paired but its role doesn't allow this."""


# Who may call each route; the policy middleware enforces it before any handler runs, and a test checks
# that every route is listed. A route missing from the table needs an owner's signed request.
#   public        no token; the handler checks anything it needs itself
#   device        any paired device (handlers still limit members to their own chats)
#   owner         an owner device
#   signed        any verified device, with a signed request
#   owner_signed  an owner's verified device, with a signed request: every control action
ROUTE_POLICY = {
    "h_device_link_create": "public", "h_device_link_claim": "public",
    "h_device_link_preview": "owner_signed", "h_device_link_approve": "owner_signed",
    "h_device_link_deny": "owner_signed",
    "h_wear_links": "device", "h_wear_link_create": "signed", "h_wear_link_delete": "signed", "h_wear_relay": "public",
    "h_encrypted_push_get": "device", "h_encrypted_push_put": "signed", "h_encrypted_push_delete": "signed",
    "h_phone_tools": "device", "h_phone_tools_put": "signed", "h_phone_tools_revoke": "signed",
    "h_phone_tools_log": "device",
    "h_context_insights": "owner", "h_context_limits": "owner",
    "h_context_operation": "owner", "h_context_compress": "owner_signed",
    "h_rooms": "paired", "h_room_state": "paired", "h_room_log": "paired",
    "h_room_create": "owner_signed", "h_room_action": "signed",
    "h_info": "public", "h_local_send": "public", "h_pair": "public", "h_ws": "public", "h_static": "public", "h_media": "public",
    "h_vapid": "public", "h_inbox_respond": "public", "h_server_key": "public", "h_address_check": "public",
    "h_me": "device", "h_connection": "device", "h_connection_status": "device", "h_unpair": "device", "h_chats": "device",
    "h_chat_create": "device", "h_chat_rename": "device", "h_chat_read": "device", "h_chat_delete": "device", "h_messages": "device",
    "h_chat_bypass_get": "owner", "h_chat_bypass_delete": "owner_signed",
    "h_message_send": "device", "h_upload": "device", "h_export": "device", "h_commands": "device",
    "h_push_prefs": "device", "h_push_prefs_put": "device", "h_shade_approvals": "device",
    "h_shade_approvals_put": "owner_signed", "h_inbox": "device", "h_webpush_subscribe": "device",
    "h_webpush_unsubscribe": "device", "h_ntfy": "device", "h_push_test": "device", "h_device_verify": "device",
    "h_devices": "owner", "h_audit": "owner",
    "h_agent": "device", "h_picker_select": "owner_signed",
    "h_chat_goal": "device", "h_goals": "device", "h_search": "device", "h_chat_files": "device",
    "h_checkpoints": "owner", "h_checkpoint": "owner", "h_checkpoint_restore": "owner_signed",
    "h_task": "device",
    "h_process_list": "owner", "h_process_detail": "owner", "h_process_stop": "owner_signed",
    "h_projects": "device", "h_project_create": "signed", "h_project_update": "signed",
    "h_project_order": "signed", "h_project_delete": "signed", "h_project_chat_create": "signed",
    "h_project_chat_move": "signed", "h_project_chat_remove": "signed",
    "h_project_rooms": "device", "h_project_room_move": "owner_signed",
    "h_models": "owner", "h_providers": "owner", "h_identity": "owner", "h_memory": "owner", "h_usage": "owner", "h_usage_hours": "owner",
    "h_model_default": "owner_signed", "h_provider_key": "owner_signed", "h_provider_key_delete": "owner_signed",
    "h_identity_put": "owner_signed", "h_memory_edit": "owner_signed",
    "h_bots": "owner", "h_bot_create": "owner_signed", "h_bot_rename": "owner_signed", "h_bot_delete": "owner_signed",
    "h_pet": "device", "h_pet_sheet": "public", "h_pet_thumb": "public", "h_pets": "owner", "h_pet_catalog": "owner",
    "h_pet_display": "owner_signed", "h_pet_adopt": "owner_signed", "h_pet_remove": "owner_signed",
    "h_system": "owner", "h_system_updates": "owner", "h_jobs": "owner", "h_job": "owner", "h_logs": "owner",
    "h_settings": "device", "h_settings_put": "owner_signed",
    "h_schedule": "owner", "h_schedule_parse": "owner",
    "h_pause": "owner_signed", "h_restart": "owner_signed", "h_update": "owner_signed",
    "h_routine_create": "owner_signed", "h_routine_edit": "owner_signed", "h_routine_delete": "owner_signed",
    "h_routine_action": "owner_signed",
    "h_sessions": "owner", "h_session_search": "owner", "h_session": "owner",
    "h_skills": "owner", "h_skill_catalog": "owner", "h_skill_content": "owner", "h_toolsets": "owner",
    "h_mcp": "owner", "h_mcp_catalog": "owner", "h_mcp_sign_in_status": "owner", "h_mcp_callback": "public",
    "h_skill_toggle": "owner_signed", "h_skill_install": "owner_signed", "h_skill_uninstall": "owner_signed",
    "h_toolset_toggle": "owner_signed", "h_approvals": "owner_signed", "h_member_tools": "owner_signed",
    "h_mcp_install": "owner_signed", "h_mcp_toggle": "owner_signed", "h_mcp_remove": "owner_signed",
    "h_mcp_test": "owner_signed", "h_mcp_reload": "owner_signed", "h_mcp_sign_in": "owner_signed",
    "h_mcp_sign_in_cancel": "owner_signed", "h_mcp_custom": "owner_signed",
    "h_rotate_token": "signed",
    "h_sync_snapshot": "device",
    "h_device_update": "owner_signed", "h_device_delete": "owner_signed", "h_pairing_code": "owner_signed",
    "h_voice_session": "device", "h_voice_transcribe": "device", "h_voice_speak": "device",
    "h_voice_stop": "device", "h_voice_end": "device", "h_voice_audio": "public",
    # Branching: paired devices, scoped to a chat they can see (same rule as sending a message).
    "h_config_catalog": "owner", "h_config_preview": "owner_signed", "h_config_apply": "owner_signed",
    "h_screen_frame": "owner", "h_screen_input": "owner_signed",
    "h_branch_state": "device", "h_branch_create": "device", "h_branch_regenerate": "device",
}

# Slash commands a member may send: their own conversation and turn, and read-only help. Everything
# else, including unknown and future commands and skills, is for owners. Names are Hermes's canonical
# command names; aliases resolve to them.
MEMBER_COMMANDS = frozenset({"new", "retry", "undo", "title", "stop", "queue", "steer", "btw", "background",
                             "status", "help"})

# Commands that approve a dangerous action or switch approvals off. Even an owner's login token isn't enough to
# send one: the request must carry the device's signature, the same as answering an approval card.
SIGNED_ONLY_COMMANDS = frozenset({"approve", "yolo", "approvals"})


def _env_mb(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name) or default)) * 1024 * 1024
    except ValueError:
        return default * 1024 * 1024


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, separators=(",", ":")))


def _error(status: int, message: str) -> web.Response:
    return _json({"error": message}, status=status)


def _busy(exc: sqlite3.OperationalError, projects: Optional[Dict[str, Any]] = None) -> web.Response:
    """A locked SQLite database is transient: ask the app to retry, never answer a bare 500."""
    body: Dict[str, Any] = {"error": "The server is busy saving that change. Try again in a moment."}
    if projects is not None:
        body["projects"] = projects
    response = _json(body, status=503)
    response.headers["Retry-After"] = "1"
    return response


def _is_contention(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _iso_ts(value: Any) -> float:
    """Seconds since the epoch for an ISO timestamp, or 0 when there isn't a readable one."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _snippet(text: str, query: str, before: int = 50, after: int = 110) -> str:
    """The part of a message around the first match (the whole query, else its earliest word), on one
    line, with … where it was cut."""
    flat = " ".join((text or "").split())
    lower, q = flat.lower(), query.lower()
    at, size = lower.find(q), len(q)
    if at < 0:
        at, size = min(((lower.find(w), len(w)) for w in q.split() if w in lower), default=(-1, 0))
    if at < 0:
        return _clip(flat, before + after)
    start, end = max(0, at - before), min(len(flat), at + size + after)
    if start:
        space = flat.find(" ", start, at)
        start = space + 1 if space != -1 else start
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


# A shade approval token is valid for 15 minutes from the push that carried it.
SHADE_TOKEN_TTL = 15 * 60


def _shown_title(chat: Dict[str, Any]) -> str:
    """The name to show for a chat. The Reports feed may be stored under its old name, so it is named by kind."""
    return HOME_TITLE if chat.get("kind") == "home" else (chat.get("title") or "")


def _client_chat(chat: Dict[str, Any]) -> Dict[str, Any]:
    """A chat dict safe to send to clients, with display title substituted."""
    return {**chat, "title": _shown_title(chat)}


def _clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


class Hub:
    # How long a newly made bot gets to start being served before the phone is told to restart the server.
    bot_start_wait = 30.0

    def __init__(self, store: Store, *, web_root: Optional[Path] = None,
                 bot_info: Optional[Callable[[], Dict[str, Any]]] = None,
                 ntfy_server: str = "https://ntfy.sh", http_client: Any = None,
                 media_dir: Optional[Path] = None, screen: Optional[screen_api.ScreenCapture] = None):
        self.store = store
        from .wear import WearRelay
        self.wear = WearRelay(self)
        self.web_root = web_root
        self.media_dir = media_dir or Path(store.path).parent / "media"
        self._bot_info = bot_info or (lambda: {"name": "Hermes", "title": "Hermes", "description": ""})
        self.ntfy_server = (ntfy_server or "https://ntfy.sh").rstrip("/")
        self._http = http_client
        self._sockets: Dict[web.WebSocketResponse, Dict[str, Any]] = {}
        # Serializes a resumable change and its journal row with the send of that same event, so a
        # socket sees seq order and can advance its cursor to the highest seq it applied.
        self._publish_lock = asyncio.Lock()
        # Explicit delivery tickets keep stream order without holding a global lock across I/O.
        self._delivery_seq = 0
        self._delivery_turn = 0
        # Tickets that finished (or were cancelled) before their turn came, and the waiter for each
        # ticket still queued. All bookkeeping is synchronous, so a cancelled task cannot be
        # interrupted half way through handing its turn on.
        self._delivery_done: set = set()
        self._delivery_waiters: Dict[int, "asyncio.Future[None]"] = {}
        self.events = EventStream(store)
        self._push_tasks: Dict[str, asyncio.Task] = {}
        self._pushed_messages: Dict[str, None] = {}
        self._typing: Set[str] = set()
        self._pair_failures: Dict[str, List[float]] = {}
        from .device_links import DeviceLinks
        self.device_links = DeviceLinks(self)
        self._alive_cache: Dict[str, tuple] = {}
        self.connection = {"mode": "direct", "url": None}
        # Set by the adapter for the Connection screen: the automatic tunnel (its .status), the address
        # phones were told to use on a direct connection, and where the hub listens.
        self.tunnel: Any = None
        self.public_url: Optional[str] = None
        self.listen = ""
        # The latest delivery to each push or address-recovery subscription, since this start: {at, ok}.
        self._delivered: Dict[str, Dict[str, Any]] = {}
        # cloudflared overrides Host with this private marker on origin requests. Never expose
        # it in /api/info: client-IP headers from ordinary/direct callers are untrusted.
        self.tunnel_host = "winglet-" + secrets.token_hex(24) + ".invalid"
        self._recovery_task = None
        self._recovery_due = {}
        self._recovery_wake = asyncio.Event()
        self._recovery_lock = asyncio.Lock()
        self._janitor: Optional[asyncio.Task] = None
        self._bots_watch: Optional[asyncio.Task] = None
        self._self_update_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._self_update_lock = asyncio.Lock()
        self.update_home: Optional[Path] = None
        self._watchdog_spawned = False
        from .handoffs import HandoffService
        self.handoffs = HandoffService(self)
        self.activity_provider: Optional[Callable[[], Dict[str, Any]]] = None
        self._bot_activity: Dict[str, Any] = {}
        self._activity_refresh: Optional[asyncio.Task] = None
        self._activity_at = 0.0
        self.activity_wait = 1.5
        # Upload limits: one file, one device per day, and everything stored. Overridable in .env.
        self.max_upload_bytes = _env_mb("WINGLET_MAX_UPLOAD_MB", 50)
        self.device_daily_upload_bytes = _env_mb("WINGLET_DAILY_UPLOAD_MB", 500)
        self.total_upload_bytes = _env_mb("WINGLET_UPLOAD_STORAGE_MB", 4096)
        self._upload_reserved: Dict[str, int] = {}  # device id -> bytes held by uploads still streaming
        # Optional providers installed by the adapter (the hub never imports Hermes).
        self.commands_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None
        # Resolves a typed command or alias to Hermes's canonical name ("" when unknown).
        self.command_resolver: Optional[Callable[[str], Optional[str]]] = None
        self.keys = keys.ServerKeys(store)
        # Hermes functions for model, providers, persona, memory and usage (plugin/hermes_api.py),
        # installed by the adapter; None turns those features off.
        self.hermes: Any = None
        # The profile's configured speech-to-text/text-to-speech bridge (plugin/hermes_api.py),
        # installed by the adapter; None turns hands-free voice off.
        self.speech: Any = None
        # Workspace checkpoints (plugin/checkpoints.py), installed by the adapter when Hermes keeps
        # them; None hides the feature entirely.
        self.checkpoints: Optional[checkpoints_api.CheckpointService] = None
        # chat id -> the model that chat is really using, when Hermes knows (installed by the adapter).
        self.chat_model: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
        # chat id -> the standing goal (/goal) its Hermes session is working on (installed by the adapter).
        self.chat_goal: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
        # Structured task activity (plugin/execution.py), installed by the adapter when Hermes offers
        # the observer hooks it needs. None keeps the feature off (old server or old Hermes).
        self.execution: Any = None
        self.phone_tools = None
        self.processes = None
        # The token a local script must present to post a message (plugin/local_send.py); None keeps the route off.
        self.local_send_token: Optional[str] = None
        self.routine_history = None
        self._routine_history_lock = asyncio.Lock()
        self.rooms = None
        self.context_insights = None
        self._pickers: Dict[str, Dict[str, Any]] = {}
        # Restarts and updates outlive this process; jobs started by this one carry its boot id.
        self.boot_id = new_id()
        self.started_at = time.time()
        self._tasks: Set[asyncio.Task] = set()
        self._update_check: Dict[str, Any] = {}
        # The daily USD->GBP rate for the Usage screen (plugin/fx.py), installed by the adapter; None adds nothing.
        self.rates: Any = None
        self._pet_thumbs = asyncio.Semaphore(PET_THUMB_FETCHES)
        # The other bots this gateway serves (Hermes profiles), installed by the adapter:
        # () -> {"bots": [{name, title, description, served}], "multiplex": bool, "reason": str}.
        self.bots_provider: Optional[Callable[[], Dict[str, Any]]] = None
        # True when bots can hand work to each other (ask_bot); the app says so when it can't.
        self.teamwork_ok: Optional[Callable[[], bool]] = None
        self._bots_cache: Optional[tuple] = None
        self._pet_choices: Dict[str, Dict[str, Any]] = {}
        # Reconnects MCP servers (Hermes's /reload-mcp), installed by the adapter. Server changes wait for it.
        self.reload_mcp: Optional[Callable[[], Awaitable[str]]] = None
        self.mcp_changed = False
        # Set by the adapter when it can cap every turn's final toolsets, which members' tool limits need.
        self.limits_members = False
        # Conversation branching (installed by the adapter; None when this Hermes can't do it).
        self.branching: Any = None
        # Hermes-side callbacks, installed by the adapter.
        self.on_user_message: Optional[InboundFn] = None
        self.on_approval: Optional[ResolveFn] = None
        # Hermes's per-session approval bypass for one chat (plugin/bridge.py), installed by the
        # adapter; None (old Hermes) hides "Allow everything in this chat".
        self.chat_approval_bypass: Any = None
        self._inbox_response_lock = asyncio.Lock()
        self.on_answer: Optional[ResolveFn] = None
        # Installed by the adapter; the hub itself never imports Hermes.
        self.hermes_version: Callable[[], str] = lambda: ""
        # Turn-based hands-free voice: sessions, signed speech files and cancellation.
        self.voice = live_voice.VoiceBridge(self)
        # Live browser screen + takeover, only when the screen_watch switch is on.
        self.screen: Optional[screen_api.ScreenCapture] = screen
        # Server-persisted projects (folders). Additive tables, created in place.
        self.projects = Projects(store)
        self.store.ensure_chat(HOME_CHAT_ID, HOME_TITLE, kind="home")

    # -- lifecycle -------------------------------------------------------------------

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=2 * 1024 * 1024, middlewares=[self._cors, self._policy])
        app["hub"] = self
        r = app.router
        r.add_get("/api/phone-tools", self.h_phone_tools)
        r.add_put("/api/phone-tools", self.h_phone_tools_put)
        r.add_delete("/api/phone-tools", self.h_phone_tools_revoke)
        r.add_get("/api/phone-tools/log", self.h_phone_tools_log)
        r.add_get("/api/info", self.h_info)
        r.add_post("/api/pair", self.h_pair)
        r.add_post(local_send.PATH, self.h_local_send)
        self.device_links.register(app)
        r.add_get("/api/ws", self.h_ws)
        r.add_get("/api/me", self.h_me)
        r.add_get("/api/connection", self.h_connection)
        r.add_get("/api/connection/status", self.h_connection_status)
        r.add_delete("/api/me", self.h_unpair)
        r.add_get("/api/chats", self.h_chats)
        r.add_post("/api/chats", self.h_chat_create)
        r.add_patch("/api/chats/{chat_id}", self.h_chat_rename)
        r.add_post("/api/chats/{chat_id}/read", self.h_chat_read)
        r.add_delete("/api/chats/{chat_id}", self.h_chat_delete)
        r.add_get("/api/chats/{chat_id}/approval-bypass", self.h_chat_bypass_get)
        r.add_delete("/api/chats/{chat_id}/approval-bypass", self.h_chat_bypass_delete)
        r.add_get("/api/chats/{chat_id}/messages", self.h_messages)
        r.add_post("/api/chats/{chat_id}/messages", self.h_message_send)
        r.add_post("/api/chats/{chat_id}/uploads", self.h_upload)
        r.add_get("/api/chats/{chat_id}/export", self.h_export)
        r.add_get("/api/chats/{chat_id}/goal", self.h_chat_goal)
        r.add_get("/api/task", self.h_task)
        r.add_get("/api/chats/{chat_id}/files", self.h_chat_files)
        r.add_get("/api/checkpoints", self.h_checkpoints)
        r.add_get("/api/checkpoints/{hash}", self.h_checkpoint)
        r.add_post("/api/checkpoints/{hash}/restore", self.h_checkpoint_restore)
        # Registered always so a flag-off route is a real 404 rather than the web app's index fallback.
        # Both handlers refuse with 404 while screen_watch is off.
        r.add_get("/api/screen/frame", self.h_screen_frame)
        r.add_post("/api/screen/input", self.h_screen_input)
        r.add_get("/api/goals", self.h_goals)
        r.add_get("/api/search", self.h_search)
        r.add_get("/api/projects", self.h_projects)
        r.add_post("/api/projects", self.h_project_create)
        r.add_put("/api/projects/order", self.h_project_order)
        r.add_patch("/api/projects/{project_id}", self.h_project_update)
        r.add_delete("/api/projects/{project_id}", self.h_project_delete)
        r.add_post("/api/projects/{project_id}/chats", self.h_project_chat_create)
        r.add_post("/api/projects/{project_id}/chats/{chat_id}", self.h_project_chat_move)
        r.add_delete("/api/projects/{project_id}/chats/{chat_id}", self.h_project_chat_remove)
        r.add_get("/api/project-rooms", self.h_project_rooms)
        r.add_post("/api/project-rooms/{room_id}", self.h_project_room_move)
        r.add_get("/api/config/catalog", self.h_config_catalog)
        r.add_post("/api/config/preview", self.h_config_preview)
        r.add_post("/api/config/apply", self.h_config_apply)
        r.add_get("/api/commands", self.h_commands)
        r.add_get("/api/wear/links", self.h_wear_links)
        r.add_post("/api/wear/links", self.h_wear_link_create)
        r.add_delete("/api/wear/links/{link_id}", self.h_wear_link_delete)
        r.add_post("/api/wear/relay", self.h_wear_relay)
        r.add_get("/api/push/prefs", self.h_push_prefs)
        r.add_put("/api/push/prefs", self.h_push_prefs_put)
        r.add_get("/api/push/shade", self.h_shade_approvals)
        r.add_put("/api/push/shade", self.h_shade_approvals_put)
        r.add_get("/api/inbox", self.h_inbox)
        r.add_post("/api/inbox/{item_id}/respond", self.h_inbox_respond)
        r.add_get("/api/push/vapid", self.h_vapid)
        r.add_post("/api/push/webpush", self.h_webpush_subscribe)
        r.add_delete("/api/push/webpush", self.h_webpush_unsubscribe)
        r.add_get("/api/push/encrypted", self.h_encrypted_push_get)
        r.add_post("/api/push/encrypted", self.h_encrypted_push_put)
        r.add_delete("/api/push/encrypted", self.h_encrypted_push_delete)
        r.add_get("/api/push/ntfy", self.h_ntfy)
        r.add_post("/api/push/test", self.h_push_test)
        r.add_get("/api/media/{media_id}/{name}", self.h_media)
        r.add_post("/api/voice/sessions", self.voice.h_voice_session)
        r.add_post("/api/voice/transcribe", self.voice.h_voice_transcribe)
        r.add_post("/api/voice/speak", self.voice.h_voice_speak)
        r.add_post("/api/voice/sessions/{session_id}/stop", self.voice.h_voice_stop)
        r.add_post("/api/voice/sessions/{session_id}/end", self.voice.h_voice_end)
        r.add_get("/api/voice/audio/{speech_id}", self.voice.h_voice_audio)
        r.add_get("/api/server-key", self.h_server_key)
        r.add_get("/api/address-check", self.h_address_check)
        r.add_get("/api/devices", self.h_devices)
        r.add_patch("/api/devices/{device_id}", self.h_device_update)
        r.add_delete("/api/devices/{device_id}", self.h_device_delete)
        r.add_post("/api/devices/pairing-code", self.h_pairing_code)
        r.add_post("/api/devices/verify", self.h_device_verify)
        r.add_post("/api/devices/me/rotate-token", self.h_rotate_token)
        r.add_get("/api/sync/snapshot", self.h_sync_snapshot)
        r.add_get("/api/audit", self.h_audit)
        r.add_get("/api/agent", self.h_agent)
        r.add_post("/api/pickers/{picker_id}/select", self.h_picker_select)
        r.add_get("/api/models", self.h_models)
        r.add_put("/api/models/default", self.h_model_default)
        r.add_get("/api/providers", self.h_providers)
        r.add_post("/api/providers/key", self.h_provider_key)
        r.add_delete("/api/providers/key/{env}", self.h_provider_key_delete)
        r.add_get("/api/identity", self.h_identity)
        r.add_put("/api/identity", self.h_identity_put)
        r.add_get("/api/memory", self.h_memory)
        r.add_post("/api/memory", self.h_memory_edit)
        r.add_get("/api/usage", self.h_usage)
        r.add_get("/api/usage/hours", self.h_usage_hours)
        r.add_get("/api/bots", self.h_bots)
        r.add_post("/api/bots", self.h_bot_create)
        r.add_patch("/api/bots/{name}", self.h_bot_rename)
        r.add_delete("/api/bots/{name}", self.h_bot_delete)
        r.add_get("/api/pet", self.h_pet)
        r.add_get("/api/pets", self.h_pets)
        r.add_get("/api/pets/catalog", self.h_pet_catalog)
        r.add_put("/api/pets/display", self.h_pet_display)
        r.add_post("/api/pets/{slug}/adopt", self.h_pet_adopt)
        r.add_delete("/api/pets/{slug}", self.h_pet_remove)
        r.add_get("/api/pets/{slug}/sheet", self.h_pet_sheet)
        r.add_get("/api/pets/{slug}/thumb", self.h_pet_thumb)
        r.add_get("/api/system", self.h_system)
        r.add_get("/api/settings", self.h_settings)
        r.add_put("/api/settings", self.h_settings_put)
        r.add_get("/api/system/updates", self.h_system_updates)
        r.add_post("/api/system/pause", self.h_pause)
        r.add_post("/api/system/restart", self.h_restart)
        r.add_post("/api/system/update", self.h_update)
        r.add_get("/api/jobs", self.h_jobs)
        r.add_get("/api/jobs/{job_id}", self.h_job)
        r.add_get("/api/logs", self.h_logs)
        r.add_get("/api/schedule", self.h_schedule)
        r.add_post("/api/schedule", self.h_routine_create)
        r.add_post("/api/schedule/parse", self.h_schedule_parse)
        r.add_patch("/api/schedule/{routine_id}", self.h_routine_edit)
        r.add_delete("/api/schedule/{routine_id}", self.h_routine_delete)
        r.add_post("/api/schedule/{routine_id}/{action}", self.h_routine_action)
        r.add_get("/api/sessions", self.h_sessions)
        r.add_get("/api/sessions/search", self.h_session_search)
        r.add_get("/api/sessions/{session_id}", self.h_session)
        r.add_get("/api/skills", self.h_skills)
        r.add_get("/api/skills/catalog", self.h_skill_catalog)
        r.add_post("/api/skills/install", self.h_skill_install)
        r.add_get("/api/skills/{name}/content", self.h_skill_content)
        r.add_put("/api/skills/{name}", self.h_skill_toggle)
        r.add_delete("/api/skills/{name}", self.h_skill_uninstall)
        r.add_get("/api/toolsets", self.h_toolsets)
        r.add_put("/api/toolsets/{name}", self.h_toolset_toggle)
        r.add_put("/api/approvals", self.h_approvals)
        r.add_put("/api/members/tools", self.h_member_tools)
        r.add_get("/api/mcp", self.h_mcp)
        r.add_post("/api/mcp", self.h_mcp_install)
        r.add_get("/api/mcp/catalog", self.h_mcp_catalog)
        r.add_post("/api/mcp/custom", self.h_mcp_custom)
        r.add_put("/api/mcp/custom/{name}", self.h_mcp_custom)
        r.add_post("/api/mcp/reload", self.h_mcp_reload)
        r.add_get("/api/mcp/sign-in/{flow_id}", self.h_mcp_sign_in_status)
        r.add_delete("/api/mcp/sign-in/{flow_id}", self.h_mcp_sign_in_cancel)
        r.add_get("/api/mcp/oauth/{name}", self.h_mcp_callback)
        r.add_put("/api/mcp/{name}", self.h_mcp_toggle)
        r.add_delete("/api/mcp/{name}", self.h_mcp_remove)
        r.add_post("/api/mcp/{name}/test", self.h_mcp_test)
        r.add_post("/api/mcp/{name}/sign-in", self.h_mcp_sign_in)
        if self.branching is not None:
            from .branching_routes import register_routes as _register_branch_routes
            _register_branch_routes(app)
        from .processes_routes import register_routes as _register_process_routes
        _register_process_routes(app)
        from . import rooms_routes
        rooms_routes.register_routes(app)
        if self.routine_history is not None:
            from .routine_history_routes import register_routes as register_routine_history
            register_routine_history(app, self)
        from . import context_insights_routes
        context_insights_routes.register_routes(app)
        r.add_get("/{tail:.*}", self.h_static)
        app.on_startup.append(self._start_janitor)
        app.on_shutdown.append(self._close_sockets)
        return app

    async def _start_janitor(self, _app: web.Application) -> None:
        if self._janitor is None:
            self._janitor = asyncio.create_task(self._janitor_loop())
            self._spawn(self.reconcile_jobs())
            self._spawn(self.handoffs.watch())
            if self.rates is not None:
                self._spawn(self.rates.run())
            try:
                if await asyncio.to_thread(self_update.record_health, VERSION, self.update_home):
                    self.audit("self_update.ok", None, f"Winglet {VERSION} started after an update")
            except Exception:
                logger.debug("[winglet] update health could not be recorded", exc_info=True)
        if self._bots_watch is None and self.bots_provider is not None:
            self._bots_watch = asyncio.create_task(self._watch_bots())
        if self.activity_provider is not None:
            self._spawn(self._watch_bot_activity())
        if self._self_update_task is None:
            self._self_update_task = asyncio.create_task(self._self_update_loop())
        if self._watchdog_task is None:
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    def _unknown_bot_activity(self) -> Dict[str, Any]:
        names = {"default", *self._bot_activity,
                 *[bot["name"] for bot in (self._bots_cache[1]["bots"] if self._bots_cache else [])]}
        return {name: {"state": "unknown", "queued": None} for name in names}

    async def refresh_bot_activity(self, fresh: bool = False) -> Dict[str, Any]:
        if self.activity_provider is None:
            return {}
        if not fresh and self._activity_at and time.monotonic() - self._activity_at < 2:
            return self._bot_activity
        if self._activity_refresh is None or self._activity_refresh.done():
            self._activity_refresh = self._spawn(self._collect_bot_activity())
        try:
            # All sockets share one scan; a slow scan continues once, without blocking hello/HTTP.
            return await asyncio.wait_for(asyncio.shield(self._activity_refresh), self.activity_wait)
        except asyncio.TimeoutError:
            self._bot_activity = self._unknown_bot_activity()
            return self._bot_activity

    async def _collect_bot_activity(self) -> Dict[str, Any]:
        provider = self.activity_provider
        if provider is None:
            return {}
        try:
            activity = await asyncio.to_thread(provider)
            if not isinstance(activity, dict):
                raise ValueError("bot activity provider returned no snapshot")
        except Exception:
            logger.debug("[winglet] bot activity unavailable", exc_info=True)
            activity = self._unknown_bot_activity()
        activity = self._add_queue_titles(activity)
        changed = activity != self._bot_activity
        self._bot_activity = activity
        self._activity_at = time.monotonic()
        if changed:
            # Transient state: reconnects take a fresh snapshot; never replay old busy states.
            async with self._publish_lock:
                ticket = self._next_delivery_ticket()
            await self._deliver_in_order(
                ticket, [({"type": "bot.activity", "activities": activity}, None, None)])
        return activity

    def _add_queue_titles(self, activity: Dict[str, Any]) -> Dict[str, Any]:
        """Give each queue row the short title its sender passed to ask_bot. Hermes admits a hand-off as "bot:" + the
        delivery id Winglet chose, so the match is exact; a row with no match keeps the first line of its request."""
        def row_key(row: Any) -> Optional[str]:
            return delivery_id_from_request(row.get("id")) if isinstance(row, dict) else None
        try:
            wanted = {row_key(row) for entry in activity.values() if isinstance(entry, dict) and isinstance(entry.get("queue"), list)
                      for row in entry["queue"]} - {None}
            titles = self.store.handoff_subjects(list(wanted)) if wanted else {}
            if not titles:
                return activity
            return {name: ({**entry, "queue": [{**row, "title": titles[row_key(row)]} if row_key(row) in titles else row
                                               for row in entry["queue"]]}
                           if isinstance(entry, dict) and isinstance(entry.get("queue"), list) else entry)
                    for name, entry in activity.items()}
        except Exception:
            logger.debug("[winglet] queue titles unavailable", exc_info=True)
            return activity

    async def _watch_bot_activity(self) -> None:
        while True:
            await asyncio.sleep(3)
            if any(not ws.closed and meta.get("visible", True) and
                   (self.current_device(meta["device"]["id"]) or {}).get("role") == "owner"
                   for ws, meta in self._sockets.items()):
                await self.refresh_bot_activity()

    async def _watch_bots(self) -> None:
        """Tell owners' phones when bots come and go, wherever they were made (Hermes Desktop, the CLI, the
        agent itself), or the gateway starts or stops serving one."""
        last = None
        while True:
            await asyncio.sleep(BOTS_WATCH_SECONDS)
            try:
                state = await asyncio.to_thread(self.bots_state, True)
                if state.get("known", True):  # an unreadable listing says nothing about which bots exist
                    if last is not None and state["bots"] != last:
                        await self.broadcast({"type": "system.bots", "bot": None, "bots": state["bots"]})
                    last = state["bots"]
            except Exception:
                logger.debug("[winglet] bot watch failed", exc_info=True)

    async def _janitor_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.sweep_uploads)
                await asyncio.to_thread(self.sweep_media)
                self.expire_jobs()
                self.store.prune()
                self._prune_memory()
                self.voice.sweep()
            except Exception:
                logger.warning("[winglet] cleanup failed", exc_info=True)
            await asyncio.sleep(JANITOR_SECONDS)

    async def _watchdog_loop(self) -> None:
        """The in-process half of the fallback: check once a minute, so a missing
        systemd timer still rolls back within the design's ten-minute grace."""
        while True:
            try:
                await asyncio.to_thread(self._maybe_spawn_watchdog)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("[winglet] watchdog check failed", exc_info=True)
            await asyncio.sleep(60)

    def _maybe_spawn_watchdog(self) -> None:
        """If systemd is missing, the plugin's own loop runs the same watchdog once
        the marker is ten minutes old. A detached process does the stopping and
        restoring, never the process about to be stopped."""
        if self._watchdog_spawned:
            return
        try:
            marker = self_update.read_marker(self.update_home)
            decision = self_update.watchdog_decision(marker, now=time.time())
            if decision != "rollback":
                return
            status = self_update.watchdog_status(self.update_home)
            if status.get("installed") and status.get("enabled") is True:
                return
            script = Path(__file__).resolve().parent / "update_watchdog.py"
            if not script.is_file():
                return
            root = self_update.hermes_home(self.update_home)
            subprocess.Popen([sys.executable, str(script), "--home", str(root)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self._watchdog_spawned = True
        except Exception:
            logger.debug("[winglet] in-process watchdog check failed", exc_info=True)

    # -- unattended server updates -----------------------------------------------------

    async def _self_update_loop(self) -> None:
        """Wait a jittered moment after startup, then check every six hours."""
        delay = self_update.CHECK_START_DELAY_SECONDS + random.uniform(0, self_update.CHECK_START_JITTER_SECONDS)
        try:
            await asyncio.sleep(delay)
            while True:
                try:
                    await self._self_update_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("[winglet] unattended update check failed", exc_info=True)
                await asyncio.sleep(self_update.CHECK_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise

    def _self_update_refused(self, version: str, gate: str, reason: str = "") -> None:
        detail = f"Winglet {version or '?'}: {gate}" + (f" ({reason})" if reason else "")
        self.audit("self_update.refused", None, detail, outcome="refused")

    async def _self_update_once(self) -> None:
        """One pass of the design's gates.  Starts the *same* job a phone update
        starts, so the existing backup/install/verify/restart path is reused."""
        h = self.hermes
        if h is None:
            return
        if not self_update.SUPPORTED:
            # systemd, /proc and fcntl are the safety net; without them it must not run.
            self._self_update_refused("", "unsupported", "Self-update needs a POSIX server.")
            return
        async with self._self_update_lock:
            try:
                marker = await asyncio.to_thread(self_update.read_marker, self.update_home)
            except ValueError as exc:
                self._self_update_refused("", "marker", str(exc))
                return
            if marker:
                self._self_update_refused(str(marker.get("to") or ""), "attempt", "an update marker is already present")
                return
            try:
                attempts = await asyncio.to_thread(self_update.read_attempts, self.update_home)
            except ValueError as exc:
                self._self_update_refused("", "attempt", str(exc))
                return
            enabled = self_update.auto_update_enabled(self.store)
            try:
                release = await asyncio.to_thread(h.latest_release, True)
            except Exception as exc:
                logger.info("[winglet] unattended release lookup failed: %s", exc)
                return
            if not release:
                return
            version = str(release.get("version") or "")
            self.audit("self_update.release_found", None, f"Winglet {version} is the newest release")
            try:
                await asyncio.to_thread(self_update.prune_attempts, version, self.update_home)
                attempts = await asyncio.to_thread(self_update.read_attempts, self.update_home)
            except ValueError as exc:
                self._self_update_refused(version, "attempt", str(exc))
                return
            attempt = attempts["attempts"].get(version) or {}
            failed_at = attempts["failures"].get(version)
            if failed_at is None:
                failed_at = attempt.get("at")
            attempt_count = int(attempt.get("count") or 0)
            idle = (not self._busy_job()) and await self._is_quiet(h)
            now = time.time()
            early = self_update.gate_reason(
                enabled=enabled, release=release, current_version=VERSION,
                running_hermes=self.hermes_version() or "", idle=idle,
                asset_ok=True, manifest_ok=True,
                attempted_release=version in attempts["permanent"],
                failed_at=failed_at, now=now, attempt_count=attempt_count)
            if early:
                self._self_update_refused(version, early)
                return
            try:
                asset = await asyncio.to_thread(h.release_plugin_asset, release)
            except Exception as exc:
                self._record_pre_swap_failure(version)
                self._self_update_refused(version, "asset", _clip(str(exc), 240))
                return
            manifest = asset.get("manifest") if isinstance(asset, dict) else None
            manifest_ok = bool(manifest) and h.hermes_supports(
                (manifest or {}).get("requires_hermes"), self.hermes_version()) is not False
            late = self_update.gate_reason(
                enabled=enabled, release=release, current_version=VERSION,
                running_hermes=self.hermes_version() or "", idle=idle,
                asset_ok=True, manifest_ok=manifest_ok,
                attempted_release=version in attempts["permanent"],
                failed_at=failed_at, now=now, attempt_count=attempt_count)
            if late:
                if late == "manifest":
                    self._record_pre_swap_failure(version)
                self._self_update_refused(version, late)
                return
            try:
                await asyncio.to_thread(self_update.note_attempt, version, self.update_home, now=now)
            except ValueError as exc:
                self._self_update_refused(version, "attempt", str(exc))
                return
            job = await self._begin_system_job("winglet_update", {
                "from": VERSION, "to": version, "message": "Updating Winglet automatically…",
                "actor": "self-update"})
            self.audit("self_update.started", None, f"started a Winglet update to {version}")
            self._spawn(self._run_winglet_update(job["id"], h, {**release, "_verified_asset": asset}))

    async def _begin_system_job(self, kind: str, detail: Dict[str, Any]) -> Dict[str, Any]:
        job, _ = self.store.create_job(kind, device_id="system", idem_key=None,
                                       detail={**detail, "boot": self.boot_id})
        await self._job_event(job)
        return job

    def _prune_memory(self) -> None:
        """Forget picker cards nobody answered and pairing failures older than the throttle's minute."""
        now = time.monotonic()
        for picker_id in [k for k, v in self._pickers.items() if now > v["expires"]]:
            self._pickers.pop(picker_id, None)
        for key in [k for k, v in self._pair_failures.items() if not v or now - v[-1] >= 60]:
            self._pair_failures.pop(key, None)

    def _spawn(self, coro) -> asyncio.Task:
        """A background task the hub keeps a reference to, so it isn't collected mid-run."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def sweep_uploads(self, now: Optional[float] = None) -> int:
        """Delete uploads that were never sent within a day: drafts abandoned, sends that never happened."""
        removed = 0
        for row in self.store.stale_uploads((now or time.time()) - UNSENT_UPLOAD_SECONDS):
            self._remove_upload(row)
            removed += 1
        return removed

    def sweep_media(self, now: Optional[float] = None) -> int:
        """Delete agent media older than the retention period, and dirs whose upload row is gone."""
        cutoff = (now or time.time()) - MEDIA_KEEP_SECONDS
        removed = 0
        try:
            children = list(self.media_dir.iterdir())
        except OSError:
            return 0
        for child in children:
            if not child.is_dir():
                continue
            if (child / REVOKED_MARKER).exists():
                shutil.rmtree(child, ignore_errors=True)  # a revoked file that outlived its row
                removed += 1
                continue
            try:
                if child.stat().st_mtime >= cutoff:
                    continue
            except OSError:
                continue
            if self.store.get_upload(child.name) is not None:
                continue  # an upload row owns this directory; its own janitor handles it
            if self.media_dir.resolve() in child.resolve().parents:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        return removed

    def _remove_upload(self, row: Dict[str, Any]) -> None:
        directory = (self.media_dir / row["id"]).resolve()
        if self.media_dir.resolve() in directory.parents:
            # Mark it before deleting anything: if the delete fails, or a crash lands between the row and the
            # files, the link must stop working at once rather than until the file ages out.
            with contextlib.suppress(OSError):
                if directory.is_dir():
                    (directory / REVOKED_MARKER).write_text("", encoding="utf-8")
            shutil.rmtree(directory, ignore_errors=True)
        self.store.delete_upload(row["id"])

    async def _close_sockets(self, _app: web.Application) -> None:
        for ws in list(self._sockets):
            with contextlib.suppress(Exception):
                await ws.close()
        for task in self._push_tasks.values():
            task.cancel()
        self._push_tasks.clear()
        if self._janitor is not None:
            self._janitor.cancel()
        self._janitor = None
        if self._bots_watch is not None:
            self._bots_watch.cancel()
            self._bots_watch = None
        for task in list(self._tasks):
            task.cancel()

    @web.middleware
    async def _cors(self, request: web.Request, handler):
        # The native app calls from its own origin-less context; browsers use the same origin as the
        # server. Allowing any origin is safe because every API call needs a bearer token (no cookies).
        if request.method == "OPTIONS":
            resp: web.StreamResponse = web.Response(status=204)
        else:
            resp = await handler(request)
        if request.path.startswith("/api/"):
            resp.headers["Access-Control-Allow-Origin"] = "*"
            resp.headers["Access-Control-Allow-Headers"] = ("Authorization, Content-Type, X-Winglet-Device, "
                                                            "X-Winglet-Time, X-Winglet-Nonce, X-Winglet-Signature")
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    # -- auth ------------------------------------------------------------------------

    def _device(self, request: web.Request) -> Optional[Dict[str, Any]]:
        auth = request.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return self.store.device_for_token(token)

    def _require(self, request: web.Request) -> Dict[str, Any]:
        device = request.get("device") or self._device(request)
        if device is None:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "not paired"}), content_type="application/json")
        return device

    @web.middleware
    async def _policy(self, request: web.Request, handler):
        if request.match_info.http_exception is not None:
            return await handler(request)  # 404/405: nothing to protect
        if self.screen is None and request.path in ("/api/screen/frame", "/api/screen/input"):
            # The switch being off is indistinguishable from the feature not existing.
            return _error(404, "Live screen is off.")
        name = getattr(request.match_info.route.handler, "__name__", "")
        level = ROUTE_POLICY.get(name, "owner_signed")
        if level == "public":
            return await handler(request)
        device = self._device(request)
        if device is None:
            return _error(401, "not paired")
        if level in ("owner", "owner_signed") and device["role"] != "owner":
            return _error(403, "Only an owner can do that.")
        bot, problem = self._requested_bot(request, device)
        if problem is not None:
            return problem
        if level in ("signed", "owner_signed"):
            problem = await self._signature_problem(request, device)
            if problem:
                logger.warning("[winglet] refused %s %s from %s: %s", request.method, request.path, device["name"], problem)
                self.store.add_audit("refused", device=device, summary=f"{request.method} {request.path}: {problem}",
                                     outcome="refused")
                # The app offers to verify the phone instead of only showing the error.
                needs = {"needs": "verify"} if problem in (VERIFY_FIRST, BAD_SIGNATURE) else {}
                return _json({"error": problem, **needs}, status=403)
        request["device"] = device
        with self._bot_context(bot):
            try:
                return await handler(request)
            except Forbidden as exc:
                return _error(403, str(exc))

    async def _signature_problem(self, request: web.Request, device: Dict[str, Any]) -> Optional[str]:
        """Why a control request can't run, or None when it's signed by this device's verified key, fresh,
        and never seen before. A bearer token alone never passes."""
        sign_key = self.store.device_sign_key(device["id"])
        if not sign_key:
            return VERIFY_FIRST
        h = request.headers
        stamp, nonce, signature = h.get("X-Winglet-Time", ""), h.get("X-Winglet-Nonce", ""), h.get("X-Winglet-Signature", "")
        if not (stamp and nonce and signature) or h.get("X-Winglet-Device") != device["id"]:
            return "This action needs a signed request from the app."
        try:
            skew = abs(time.time() - float(stamp))
        except ValueError:
            return "This action needs a signed request from the app."
        if not math.isfinite(skew) or skew > keys.CLOCK_SKEW_SECONDS:
            return "This request has expired. Check that this device's clock is right, then try again."
        if not 16 <= len(nonce) <= 64:
            return "This action needs a signed request from the app."
        payload = keys.signing_payload(request.method, request.raw_path, await request.read(), device["id"], stamp, nonce)
        if not keys.verify_device_signature(sign_key, payload, signature):
            return BAD_SIGNATURE
        if not self.store.use_nonce(nonce, keys.CLOCK_SKEW_SECONDS):
            return "This request was already used."
        # Remember which key actually validated this request: the key was read before the body, so a
        # rotation during that read must not let the revoked key's request be blessed by the new one.
        request["verified_sign_key"] = sign_key
        return None

    # -- who sees what -------------------------------------------------------------------

    @staticmethod
    def can_see(device: Optional[Dict[str, Any]], chat: Optional[Dict[str, Any]]) -> bool:
        """Owners see every chat; a member sees the chats they started."""
        if chat is None or device is None:
            return False
        return device.get("role") == "owner" or chat.get("owner_device") == device["id"]

    def _visible_chat(self, device: Dict[str, Any], chat_id: str) -> Dict[str, Any]:
        chat = self.store.get_chat(chat_id)
        if not self.can_see(device, chat):
            raise web.HTTPNotFound(text=json.dumps({"error": "This chat was deleted."}), content_type="application/json")
        return chat

    def visible_chats(self, device: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The current bot's chats this device may see."""
        return [_client_chat(c) for c in self.store.list_chats(bot=_BOT.get()) if self.can_see(device, c)]

    def _in_bot(self, chat_id: str) -> bool:
        """Whether a chat belongs to the current bot."""
        chat = self.store.get_chat(chat_id)
        return chat is not None and (chat.get("bot") or None) == _BOT.get()

    def pending_for(self, device: Dict[str, Any]) -> int:
        return self.store.pending_count_for(_BOT.get(), None if device.get("role") == "owner" else device["id"])

    def home_chat(self, device: Dict[str, Any]) -> str:
        """Owners share the main chat; each other bot has one too. Each member gets one of their own, made on
        first use."""
        bot = _BOT.get()
        if bot:
            chat_id = "b-" + bot
            self.store.ensure_chat(chat_id, self.bot()["title"], bot=bot)
            return chat_id
        if device.get("role") == "owner":
            return "general"
        chat_id = "m-" + device["id"]
        self.store.ensure_chat(chat_id, device["name"], owner_device=device["id"])
        return chat_id

    def me(self, device: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": device["id"], "name": device["name"], "role": device["role"], "verified": device["verified"],
                "home_chat": self.home_chat(device)}

    def audit(self, action: str, device: Optional[Dict[str, Any]], summary: str = "", outcome: str = "ok") -> None:
        self.store.add_audit(action, device=device, summary=summary, outcome=outcome)

    def action_signature(self, item_id: str, choice: str, epoch: int = 0) -> str:
        """HMAC used for one-tap notification action links (no bearer token available there).

        Epoch 0 keeps the original ``item:choice`` input, so deny links already in a shade survive
        upgrades and stay valid for devices that never enable shade approvals. A non-zero epoch
        folds the device counter in, so flipping the toggle invalidates older shade signatures.
        """
        key = self.store.secret("action_key").encode()
        material = f"{item_id}:{choice}" + (f":{int(epoch)}" if epoch else "")
        return hmac.new(key, material.encode(), hashlib.sha256).hexdigest()[:32]

    def push_options(self, device: Optional[Dict[str, Any]]) -> Dict[str, bool]:
        return {"shade_approvals": bool(device and device.get("shade_approvals"))}

    # -- info & pairing ------------------------------------------------------------------

    def bot(self) -> Dict[str, Any]:
        """Who the current bot is: the profile this gateway runs as, or another one it serves."""
        name = _BOT.get()
        if name:
            row = next((b for b in self.bots() if b["name"] == name), None) or {"name": name, "title": name}
            return {"name": row["name"], "title": row.get("title") or row["name"], "description": row.get("description") or ""}
        info = dict(self._bot_info() or {})
        info.setdefault("name", "Hermes")
        info.setdefault("title", info["name"])
        info.setdefault("description", "")
        return info

    @staticmethod
    def bot_name() -> Optional[str]:
        """The other bot this request is about, or None for the profile the gateway runs as."""
        return _BOT.get()

    def server_id(self) -> str:
        return self.store.secret("server_id", lambda: secrets.token_hex(6))

    # -- bots: other Hermes profiles this gateway serves ---------------------------------------

    def bots_state(self, fresh: bool = False) -> Dict[str, Any]:
        """{bots: [{name, title, description, served}], multiplex, reason}, read again every few seconds so a bot
        made in Hermes Desktop or the CLI shows up without a restart."""
        if self.bots_provider is None:
            return {"bots": [], "multiplex": False, "reason": ""}
        now = time.monotonic()
        if fresh or self._bots_cache is None or now - self._bots_cache[0] > BOTS_CACHE_SECONDS:
            try:
                state = self.bots_provider() or {}
            except Exception:
                logger.debug("[winglet] couldn't list bots", exc_info=True)
                if self._bots_cache:
                    return self._bots_cache[1]  # the last good list; try again on the next call
                # Nothing known yet: say so, so phones keep the bots they have instead of dropping them all.
                return {"bots": [], "multiplex": False, "reason": "", "known": False}
            self._bots_cache = (now, {"bots": list(state.get("bots") or []), "multiplex": bool(state.get("multiplex")),
                                      "reason": str(state.get("reason") or "")})
        return self._bots_cache[1]

    def _teamwork_works(self) -> bool:
        try:
            return bool(self.teamwork_ok and self.teamwork_ok())
        except Exception:
            return False

    def bots(self) -> List[Dict[str, Any]]:
        return self.bots_state()["bots"]

    def _requested_bot(self, request: web.Request, device: Dict[str, Any]):
        """(bot, None) for the request's `bot` parameter, or (None, error response). Members talk to the main
        bot only."""
        raw = request.query.get("bot", "").strip()
        if not raw or raw == "default":
            return None, None
        if device.get("role") != "owner":
            return None, _error(403, "Only an owner can talk to other bots.")
        if not _BOT_NAME.fullmatch(raw) or not any(b["name"] == raw for b in self.bots_state(fresh=raw not in
                                                                                        {b["name"] for b in self.bots()})["bots"]):
            return None, _error(404, "That bot isn't on this server any more.")
        return raw, None

    @contextlib.contextmanager
    def _bot_context(self, bot: Optional[str]):
        """Hub and Hermes calls inside are about this bot (Hermes calls run as its profile)."""
        token = _BOT.set(bot)
        scoped = bool(bot) and self._has_attr(self.hermes, "set_bot")
        hermes_token = self.hermes.set_bot(bot) if scoped else None
        try:
            yield
        finally:
            if scoped:
                self.hermes.reset_bot(hermes_token)
            _BOT.reset(token)

    @staticmethod
    def _has_attr(obj: Any, name: str) -> bool:
        return obj is not None and callable(getattr(obj, name, None))

    def current_device(self, device_id: str, fresh: bool = False) -> Optional[Dict[str, Any]]:
        """A device as it is now, or None once unpaired. Unpairing or a role change can happen in
        another process (the CLI), so this reads the database, cached for a moment to keep streaming
        broadcasts cheap. Anything that decides what a device may do passes `fresh=True`, which skips
        the cache (and refreshes it), so a demotion made from the CLI applies at once."""
        now = time.monotonic()
        cached = self._alive_cache.get(device_id)
        if cached and not fresh and now - cached[1] < ALIVE_CACHE_SECONDS:
            return cached[0]
        device = self.store.get_device(device_id)
        self._alive_cache[device_id] = (device, now)
        return device

    def device_alive(self, device_id: str) -> bool:
        return self.current_device(device_id) is not None

    def features(self) -> Dict[str, bool]:
        """What this server can do. The app hides anything that isn't listed as true."""
        handsfree = self.voice.available
        checkpoints = self.checkpoints is not None
        branching = bool(self.branching is not None and self._has(self.branching, "available")
                         and self.branching.available())
        return {"phone_tools": self.phone_tools is not None, "routine_history": self.routine_history is not None, "routine_run_detail": self.routine_history is not None, **(self.context_insights.capabilities() if self.context_insights else {k:False for k in ("session_context","context_compression","provider_limits","usage_insights")}), "rooms": self.rooms is not None and self.rooms.available(),
                "room_mentions": self.rooms is not None and self.rooms.available(),
                "project_rooms": self.rooms is not None and self.rooms.available(),
                "project_rooms_sync": self.rooms is not None and self.rooms.available(), "rooms_member_write": False,
                "chat_approval_bypass": self.chat_approval_bypass is not None,
                "wear_relay": True, "wear_reply": True, "encrypted_push": True, "webpush": True, "ntfy": True, "approvals": True, "questions": True, "uploads": True, "voice": True,
                "replies": True, "export": True, "mute": True, "status_updates": True, "roles": True,
                "signed_actions": True, "device_linking": True, "ws_auth": True, "pickers": True, "agent": self.hermes is not None,
                "control": self.hermes is not None, "goals": self.chat_goal is not None, "search": True, "files": True,
                "abilities": self.hermes is not None, "commands": self.commands_provider is not None,
                "sessions": self.hermes is not None and self._has(self.hermes, "sessions_available"),
                "pets": self.hermes is not None and self._has(self.hermes, "pets_available"),
                "pet_sources": self.hermes is not None and self._has(self.hermes, "pets_available")
                               and self._has_attr(self.hermes, "pet_catalog_from"),
                "bots": self.bots_provider is not None and self.hermes is not None and self._has(self.hermes, "bots_available"),
                "bot_teamwork": self._teamwork_works(),
                # Hands-free voice is the turn loop the app implements. `voice_live` stays false: this
                # server has no full-duplex audio, and calling the loop "live" would be a lie.
                "voice_handsfree": handsfree, "voice_live": False, "voice_barge_in": handsfree,
                # Checkpoints: listing/preview, and the separate live restore this Hermes can do.
                "checkpoints": checkpoints, "checkpoint_diff": checkpoints,
                "checkpoint_restore": checkpoints and self.checkpoints.can_restore,
                "chat_branching": branching, "message_editing": branching, "regeneration": branching,
                "task_activity": self.execution is not None,
                "processes": self.processes is not None and self.processes.available(),
                "process_output": self.processes is not None and self.processes.available(),
                "process_stop": self.processes is not None and self.processes.available(),
                **{key: self.hermes is not None and self._has(self.hermes, "config_available")
                   for key in ("config_catalog", "config_validate", "config_edit")},
                "connection_status": True, "projects": True, "event_replay": True, "quoted_comments": True,
                "screen_watch": self.screen is not None}

    def about(self) -> Dict[str, Any]:
        return {"version": VERSION, "protocol": PROTOCOL, "min_app_protocol": MIN_APP_PROTOCOL,
                "hermes_version": self.hermes_version() or "", "features": self.features()}

    async def h_info(self, request: web.Request) -> web.Response:
        return _json({"app": "winglet", "server_id": self.server_id(), "bot": self.bot(),
                      "connection": self.connection, **self.about()})

    def _pair_peer(self, request: web.Request) -> str:
        peer = request.remote or "?"
        try:
            if (self.connection["mode"] == "quick" and ipaddress.ip_address(peer).is_loopback
                    and request.headers.get("Host") == self.tunnel_host):
                return str(ipaddress.ip_address(request.headers.get("CF-Connecting-IP", "")))
        except ValueError:
            pass  # Missing/malformed proxy headers use the socket's address.
        return peer

    def _pair_throttled(self, key: str) -> bool:
        """True once ``key`` (a peer or a device) has guessed wrong too often in the last minute."""
        now = time.monotonic()
        recent = [t for t in self._pair_failures.pop(key, []) if now - t < 60]
        if recent:
            self._pair_failures[key] = recent
        return len(recent) >= PAIR_FAILURES_PER_MINUTE

    def _pair_failed(self, key: str) -> None:
        if len(self._pair_failures) > 1000:  # many peers guessing at once: drop the ones whose minute is up
            self._prune_memory()
        self._pair_failures.setdefault(key, []).append(time.monotonic())

    async def h_pair(self, request: web.Request) -> web.Response:
        peer = self._pair_peer(request)
        if self._pair_throttled(peer):
            return _error(429, "Too many attempts. Wait a minute and try again.")
        try:
            body = await request.json()
        except Exception:
            return _error(400, "invalid JSON")
        if not isinstance(body, dict):
            return _error(400, "expected a JSON object")
        sign_key, verified = "", False
        if body.get("sealed"):
            # Current apps seal the request to the server key whose fingerprint was in the QR code, so
            # nobody in between can swap in their own signing key.
            try:
                body = self.keys.unseal_json(str(body["sealed"]), "pair")
            except (keys.SealError, ValueError):
                self._pair_failed(peer)
                return _error(400, "This pairing request couldn't be opened. Scan a new code and try again.")
            sign_key = str(body.get("sign_key") or "")
            if sign_key and not keys.valid_public_key(sign_key):
                return _error(400, "invalid signing key")
            verified = bool(sign_key) and body.get("pinned") is True
        role = self.store.redeem_pair_code(str(body.get("code") or ""))
        if role is None:
            self._pair_failed(peer)
            return _error(403, "This pairing code is invalid or expired. Run `hermes winglet pair` for a new one.")
        self._pair_failures.pop(peer, None)
        device, token = self.store.add_device(str(body.get("device_name") or ""), str(body.get("platform") or ""),
                                              role=role, sign_key=sign_key, verified=verified)
        logger.info("[winglet] paired new device %s (%s) as %s", device["name"], device["platform"] or "unknown", role)
        self.audit("device.paired", device, f"{device['name']} ({device['platform'] or 'unknown'}) as {role}"
                   + ("" if verified else ", not verified"))
        address = self._recovery_credentials(device) if device["platform"] == "android" else None
        return _json({"token": token, "device": device, "me": self.me(device), "server_id": self.server_id(),
                      "bot": self.bot(), "recovery": address})

    async def h_server_key(self, request: web.Request) -> web.Response:
        return _json(self.keys.public_info())

    def addresses(self) -> List[str]:
        """Where this server says phones can reach it: the tunnel's address, or the one set for direct use."""
        url = self.connection.get("url") if self.connection.get("mode") == "quick" else self.public_url
        return [url] if url else []

    async def h_address_check(self, request: web.Request) -> web.Response:
        """Public: a phone checks a new address with this before sending its token there. It names one
        address and gets a signed yes or no, so the list itself (maybe a private network's name) stays private."""
        url = request.query.get("url", "").strip()
        if not url or len(url) > 2048:
            return _error(400, "url is required")
        listed = url.rstrip("/") in [a.rstrip("/") for a in self.addresses()]
        return _json(self.keys.sign_address(self.server_id(), url, listed))

    def _recovery_credentials(self, device: dict) -> Optional[dict]:
        if self.connection["mode"] != "quick" or not self.ntfy_server.startswith("https://"):
            return None
        mine = next((s for s in self.store.list_push_subs("recovery") if s["device_id"] == device["id"]), None)
        if mine is None:
            data = recovery.credentials(self.ntfy_server)
            self.store.add_push_sub(device["id"], "recovery", data["server"] + "/" + data["topic"], data)
            self._recovery_wake.set()
        else:
            data = mine["data"]
        # The revision at enrollment is already current. Only later addresses may replace it.
        return {**data, "revision": int(self.store.get_kv("connection_revision") or 0)}

    async def h_connection(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json({"recovery": self._recovery_credentials(device) if device["platform"] == "android" else None})

    async def h_connection_status(self, request: web.Request) -> web.Response:
        """How this server is reached, and whether this device's notifications and address recovery work."""
        device = self._require(request)
        owner = device.get("role") == "owner"
        quick = self.connection.get("mode") == "quick"
        mine = [sub for sub in self.store.list_push_subs() if sub["device_id"] == device["id"]]

        def latest(kinds):
            seen = [self._delivered[sub["id"]] for sub in mine if sub["kind"] in kinds and sub["id"] in self._delivered]
            return max(seen, key=lambda d: d["at"]) if seen else None

        tunnel = None
        if quick:
            status = dict(getattr(self.tunnel, "status", None) or {"state": "starting", "since": self.started_at})
            if not owner:
                status["error"] = None  # Errors can name paths on the server.
            tunnel = status
        address_at = self.store.get_kv("connection_url_at") if quick else None
        result = {
            "mode": "quick" if quick else "direct",
            "url": (self.addresses() or [None])[0],
            "address_since": float(address_at) if address_at and self.connection.get("url") else None,
            "address_changes": int(self.store.get_kv("connection_revision") or 0) if quick else None,
            "tunnel": tunnel,
            "recovery": {"enrolled": any(sub["kind"] == "recovery" for sub in mine), "last": latest(("recovery",))}
            if quick and device["platform"] == "android" else None,
            "push": {"encrypted": sum(sub["kind"] == encrypted_push.KIND for sub in mine),
                     "ntfy": sum(sub["kind"] == "ntfy" for sub in mine),
                     "webpush": sum(sub["kind"] == "webpush" for sub in mine),
                     "last": latest(("ntfy", "webpush", encrypted_push.KIND)), "ntfy_server": urlsplit(self.ntfy_server).hostname or ""},
        }
        if owner:
            result["listen"] = self.listen
            result["web_keys"] = self._secrets_refused({"platform": "web"}) is None
        return _json(result)

    async def set_connection(self, url: Optional[str]) -> None:
        self.connection = {"mode": "quick", "url": url}
        if url:
            if self.store.get_kv("connection_url") != url:
                self.store.set_kv("connection_revision", str(int(self.store.get_kv("connection_revision") or 0) + 1))
                self.store.set_kv("connection_url", url)
                self.store.set_kv("connection_url_at", str(time.time()))
                self._recovery_due.clear()
                self._recovery_wake.set()
            if self._recovery_task is None:
                self._recovery_task = asyncio.create_task(self._recovery_loop())

    async def _recovery_loop(self) -> None:
        while True:
            self._recovery_wake.clear()
            try:
                await self.publish_addresses()
            except Exception:  # never stop recovering addresses over one bad subscription
                logger.warning("[winglet] publishing the address failed", exc_info=True)
            try:
                await asyncio.wait_for(self._recovery_wake.wait(), timeout=300)
            except asyncio.TimeoutError:
                pass

    async def publish_addresses(self) -> None:
        async with self._recovery_lock:
            await self._publish_addresses()

    async def _publish_addresses(self) -> None:
        url = self.connection.get("url")
        if not url or self.connection["mode"] != "quick":
            return
        revision = int(self.store.get_kv("connection_revision") or 0)
        for sub in self.store.list_push_subs("recovery"):
            if self.connection.get("url") != url:
                return  # A rotated URL supersedes the remainder of this batch.
            if self._recovery_due.get(sub["id"], 0) > time.monotonic():
                continue
            if not self.store.get_device(sub["device_id"]):
                continue
            try:
                message = recovery.encrypt(sub["data"], self.server_id(), sub["device_id"], url, revision)
                client = await self._client()
                response = await client.post(sub["data"]["server"], json={
                    "topic": sub["data"]["topic"], "message": message}, timeout=15)
                # Refresh every six hours so phones returning after ntfy's cache expires can recover.
                if self.connection.get("url") == url:
                    self._recovery_due[sub["id"]] = time.monotonic() + (6 * 3600 if response.status_code < 300 else 300)
                self._delivered[sub["id"]] = {"at": time.time(), "ok": response.status_code < 300}
                if response.status_code >= 300:
                    logger.warning("[winglet] address recovery publish rejected: HTTP %s", response.status_code)
            except Exception:
                if self.connection.get("url") == url:
                    self._recovery_due[sub["id"]] = time.monotonic() + 300
                self._delivered[sub["id"]] = {"at": time.time(), "ok": False}
                logger.warning("[winglet] address recovery publish failed; will retry")

    async def h_me(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json({"device": device, "me": self.me(device), "bot": self.bot(), "server_id": self.server_id()})

    async def h_unpair(self, request: web.Request) -> web.Response:
        device = self._require(request)
        self.store.remove_device(device["id"])
        self._alive_cache.pop(device["id"], None)
        for ws, meta in list(self._sockets.items()):
            if meta["device"]["id"] == device["id"]:
                await ws.close()
        return _json({"ok": True})

    # -- chats & messages ----------------------------------------------------------------

    async def h_wear_links(self, request: web.Request) -> web.Response:
        return await self.wear.links(request)

    async def h_wear_link_create(self, request: web.Request) -> web.Response:
        return await self.wear.create(request)

    async def h_wear_link_delete(self, request: web.Request) -> web.Response:
        return await self.wear.delete(request)

    async def h_wear_relay(self, request: web.Request) -> web.Response:
        return await self.wear.relay(request)

    async def h_chats(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json({"chats": self.visible_chats(device)})

    async def h_chat_create(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        chat = await self.publish(
            lambda: self.store.create_chat(str(body.get("title") or ""),
                                           owner_device=None if device["role"] == "owner" else device["id"],
                                           bot=_BOT.get()),
            lambda row: {"type": "chat.update", "chat": _client_chat(row)})
        return _json({"chat": _client_chat(chat)})

    async def h_chat_rename(self, request: web.Request) -> web.Response:
        device = self._require(request)
        chat_id = request.match_info["chat_id"]
        self._visible_chat(device, chat_id)
        body = await self._body(request)
        chat = await self.publish(lambda: self.store.rename_chat(chat_id, str(body.get("title") or "")),
                                  lambda row: {"type": "chat.update", "chat": _client_chat(row)})
        if chat is None:
            return _error(404, "no such chat")
        return _json({"chat": _client_chat(chat)})

    async def h_chat_read(self, request: web.Request) -> web.Response:
        """The reader has read this chat up to ``position``. One mark per chat, so every device sees it."""
        device = self._require(request)
        chat_id = request.match_info["chat_id"]
        self._visible_chat(device, chat_id)
        body = await self._body(request)
        position = body.get("position")
        if isinstance(position, bool) or not isinstance(position, int) or position < 0:
            return _error(400, "position must be a whole number")
        moved = await self.publish(
            lambda: True if self.store.mark_read(chat_id, position) else None,
            lambda _: {"type": "chat.update", "chat": _client_chat(cast(Dict[str, Any], self.store.get_chat(chat_id)))})
        chat = self.store.get_chat(chat_id)
        if chat is None:
            return _error(404, "no such chat")
        return _json({"chat": _client_chat(chat), "moved": bool(moved)})

    # -- naming chats from Hermes's own session title ------------------------------------------------

    def can_auto_title(self, chat_id: str) -> bool:
        """True while a chat is still unnamed, or still carries the name we gave it ourselves.

        A name somebody typed (or a branch, room or project title) is never replaced.
        """
        chat = self.store.get_chat(chat_id)
        if chat is None or chat.get("kind") not in (None, "chat"):
            return False
        current = chat.get("title") or ""
        return current == "New chat" or current == self.store.get_kv(f"autotitle:{chat_id}")

    async def auto_title_chat(self, chat_id: str, title: str) -> bool:
        """Name a chat after the title Hermes made for its session. Returns True when the name changed."""
        title = " ".join(str(title or "").split())[:80]
        if not title or not self.can_auto_title(chat_id):
            return False

        def write() -> Any:
            chat = self.store.get_chat(chat_id)
            if chat is None or (chat.get("title") or "") == title:
                return None
            row = self.store.rename_chat(chat_id, title)
            self.store.set_kv(f"autotitle:{chat_id}", title)
            return row

        chat = await self.publish(write, lambda row: {"type": "chat.update", "chat": _client_chat(row)})
        return chat is not None

    async def h_chat_delete(self, request: web.Request) -> web.Response:
        device = self._require(request)
        chat_id = request.match_info["chat_id"]
        if chat_id == HOME_CHAT_ID:
            return _error(400, "the Reports chat can't be deleted")
        chat = self._visible_chat(device, chat_id)
        if device["role"] != "owner" and chat_id == self.home_chat(device):
            return _error(400, "This is your main chat; it can't be deleted.")
        files = self.store.chat_uploads(chat_id)

        def delete() -> Optional[Dict[str, Any]]:
            if not self.store.delete_chat(chat_id):
                return None
            return {"chat_id": chat_id, "owner_device": chat.get("owner_device"), "bot": chat.get("bot")}

        gone = await self.publish(delete, lambda info: {"type": "chat.delete", **info})
        if gone is None:
            return _error(404, "no such chat")
        if self.execution is not None:
            self.execution.forget_chat(chat_id)
        await asyncio.to_thread(lambda: [self._remove_upload(row) for row in files])
        return _json({"ok": True})

    # -- projects (folders) -----------------------------------------------------------------

    async def _project_body(self, request: web.Request) -> Dict[str, Any]:
        """Mutation fields from the JSON body, with query fallbacks for DELETE clients."""
        body = await self._body(request)
        for key in ("revision", "client_id", "from_revision", "from_project_id"):
            if key not in body and request.query.get(key):
                body[key] = request.query[key]
        return body

    def _projects_snapshot(self, device: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            return self.projects.snapshot(device, _BOT.get())
        except Exception:
            return None

    async def _project_change(self, request: web.Request, action: str, summary: str, call) -> web.Response:
        device = self._require(request)
        try:
            result = call()
            await self.broadcast_projects(_BOT.get())
            self.audit(action, device, summary)
            return _json({**result, "projects": self.projects.snapshot(device, _BOT.get())})
        except ProjectConflict as exc:
            # A stale revision: hand back the current snapshot so the phone can roll back and redraw.
            return _json({"error": str(exc),
                          "projects": self.projects.snapshot(device, _BOT.get())}, status=exc.status)
        except ProjectError as exc:
            return _error(exc.status, str(exc))
        except sqlite3.OperationalError as exc:
            if _is_contention(exc):
                return _busy(exc, self._projects_snapshot(device))
            raise

    async def h_projects(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json({"projects": self.projects.snapshot(device, _BOT.get())})

    async def h_project_rooms(self, request: web.Request) -> web.Response:
        from .rooms import RoomError
        device = self._require(request)
        if self.rooms is None:
            return _error(409, "Rooms are unavailable.")
        try:
            links = self.store._all('SELECT pr.room_id, p.id AS project_id, p.bot, p.revision '
                                    'FROM project_rooms pr JOIN projects p ON p.id=pr.project_id '
                                    'WHERE p.owner_device IS NULL')
            visible = self.rooms.project_room_metadata(device, [link['room_id'] for link in links])
            result = []
            for link in links:
                room = visible.get(link['room_id'])
                if room:
                    members = json.loads(room['members'])
                    result.append({'id': room['id'], 'title': room['title'], 'project_id': link['project_id'],
                                   'project_bot': link['bot'] or None, 'project_revision': link['revision'],
                                   'bot_missing': (link['bot'] or 'default') not in [m['profile'] for m in members]})
            return _json({'rooms': result})
        except RoomError as exc:
            return _error(exc.status, str(exc))

    async def h_project_room_move(self, request: web.Request) -> web.Response:
        from .rooms import RoomError
        device = self._require(request)
        if self.rooms is None:
            return _error(409, "Rooms are unavailable.")
        body = await self._project_body(request)
        room_id = request.match_info['room_id']
        try:
            device = self.rooms._actor(device, owner=True)
            with self.rooms._db() as db:
                db.execute('BEGIN IMMEDIATE')
                try:
                    row = self.rooms._room(db, device, room_id)
                    room = {**row, 'members': json.loads(row['members'])}
                    result = self.projects.move_room(device, _BOT.get(), room_id, body.get('project_id'), body, room)
                finally:
                    db.rollback()
        except RoomError as exc:
            return _error(exc.status, str(exc))
        except ProjectConflict as exc:
            return _json({'error': str(exc), 'projects': self.projects.snapshot(device, _BOT.get())}, status=exc.status)
        except ProjectError as exc:
            return _error(exc.status, str(exc))
        except sqlite3.OperationalError as exc:
            if _is_contention(exc):
                return _busy(exc, self._projects_snapshot(device))
            raise
        try:
            await self.broadcast_projects(_BOT.get())
            if result.get('from_project_id') and result.get('from_project_bot') != _BOT.get():
                await self.broadcast_projects(result.get('from_project_bot'))
            self.audit('project.room.move', device, f'moved room {room_id}')
            return _json({**result, 'projects': self.projects.snapshot(device, _BOT.get())})
        except sqlite3.OperationalError as exc:
            if _is_contention(exc):
                return _busy(exc, self._projects_snapshot(device))
            raise

    async def h_project_create(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        return await self._project_change(request, "project.create",
                                          f"project “{str(body.get('name') or '')[:60]}”",
                                          lambda: self.projects.create(self._require(request), _BOT.get(), body))

    async def h_project_update(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        project_id = request.match_info["project_id"]
        verb = "renamed" if "name" in body else "archived" if body.get("archived") is True else "restored"
        return await self._project_change(request, "project.update", f"{verb} project {project_id}",
                                          lambda: self.projects.update(self._require(request), _BOT.get(), project_id, body))

    async def h_project_order(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        return await self._project_change(request, "project.order", "reordered projects",
                                          lambda: self.projects.reorder(self._require(request), _BOT.get(), body))

    async def h_project_delete(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        project_id = request.match_info["project_id"]
        return await self._project_change(request, "project.delete", f"deleted project {project_id}",
                                          lambda: self.projects.delete(self._require(request), _BOT.get(),
                                                                       project_id, body))

    async def h_project_chat_create(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        project_id = request.match_info["project_id"]
        return await self._project_change(request, "project.chat.create", f"new chat in project {project_id}",
                                          lambda: self.projects.create_chat(self._require(request), _BOT.get(),
                                                                            project_id, body))

    async def h_project_chat_move(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        project_id, chat_id = request.match_info["project_id"], request.match_info["chat_id"]
        return await self._project_change(request, "project.chat.move", f"moved chat {chat_id} to {project_id}",
                                          lambda: self.projects.move_chat(self._require(request), _BOT.get(),
                                                                          project_id, chat_id, body))

    async def h_project_chat_remove(self, request: web.Request) -> web.Response:
        body = await self._project_body(request)
        project_id, chat_id = request.match_info["project_id"], request.match_info["chat_id"]
        return await self._project_change(request, "project.chat.remove", f"removed chat {chat_id} from {project_id}",
                                          lambda: self.projects.remove_chat(self._require(request), _BOT.get(),
                                                                            project_id, chat_id, body))

    async def h_messages(self, request: web.Request) -> web.Response:
        device = self._require(request)
        chat_id = request.match_info["chat_id"]
        self._visible_chat(device, chat_id)
        try:
            before = float(request.query["before"]) if request.query.get("before") else None
            before_position = int(request.query["before_position"]) if request.query.get("before_position") else None
            limit = int(request.query.get("limit") or 50)
            if before_position is not None and before_position < 1:
                raise ValueError
        except ValueError:
            return _error(400, "before and limit must be numbers; before_position must be a positive integer")
        before_id = request.query.get("before_id") or None
        messages = self.store.list_messages(chat_id, before_position=before_position, before_id=before_id,
                                            before=before, limit=limit)
        # Tombstones repair what a reconnect missed: the newest page carries them, older pages needn't.
        first_page = before is None and before_position is None and before_id is None
        return _json({"messages": messages, "deleted_ids": self.store.deleted_message_ids(chat_id) if first_page else []})

    async def h_message_send(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        device = self._device(request)
        if device is None:
            return _error(401, "This pairing was revoked. Reconnect before sending.")
        try:
            self._visible_chat(device, request.match_info["chat_id"])
        except sqlite3.OperationalError as exc:
            if _is_contention(exc):
                return _busy(exc, self._projects_snapshot(device))
            raise
        signed = False
        if device["role"] == "owner" and self._signed_only_command(str(body.get("text") or "")):
            problem = await self._signature_problem(request, device)
            if problem:
                needs = {"needs": "verify"} if problem in (VERIFY_FIRST, BAD_SIGNATURE) else {}
                return _json({"error": problem, **needs}, status=403)
            signed = True
        attachments = body.get("attachments") or []
        if not isinstance(attachments, list) or not all(isinstance(a, str) for a in attachments):
            return _error(400, "attachments must be a list of upload ids")
        try:
            message = await self.user_message(device, request.match_info["chat_id"], str(body.get("text") or ""),
                                              str(body.get("client_id") or ""), attachments=attachments,
                                              reply_to=str(body.get("reply_to") or ""),
                                              hidden=body.get("hidden") is True, quote=body.get("quote"), signed=signed)
        except MessageRejected as exc:
            return _error(400, str(exc))
        except sqlite3.OperationalError as exc:
            if _is_contention(exc):
                return _busy(exc, self._projects_snapshot(device))
            raise
        if message is None:
            return _error(400, "empty message")
        return _json({"message": message})

    async def user_message(self, device: Dict[str, Any], chat_id: str, text: str,
                           client_id: str = "", *, attachments: Optional[List[str]] = None,
                           reply_to: str = "", hidden: bool = False, quote=None,
                           signed: bool = False) -> Optional[Dict[str, Any]]:
        """`signed` is for the one caller that has checked the request's signature (the signed HTTP route); every
        other way in (the socket, the watch, a branch) is refused a command that needs one."""
        raw = (text or "").strip()
        if len(raw) > MAX_TEXT:
            # Never slice: a cut message is lost text the sender cannot see.
            raise MessageRejected(f"This message is {len(raw):,} characters; messages are limited to {MAX_TEXT:,}. It was not sent.")
        text = raw
        attachments = list(dict.fromkeys(attachments or []))
        if (not text and not attachments) or not chat_id:
            return None
        if len(attachments) > MAX_ATTACHMENTS:
            raise MessageRejected(f"At most {MAX_ATTACHMENTS} attachments per message.")
        if client_id:
            # A retry of something we already have (the reply to the first try was lost): don't run it twice.
            existing = self.store.find_user_message(chat_id, client_id)
            if existing is not None:
                return existing
        if self.context_insights is not None and self.context_insights.busy(chat_id):
            raise MessageRejected("Hermes is updating this chat context. Wait for the result before sending.")
        if not signed and device["role"] == "owner" and self._signed_only_command(text):
            raise MessageRejected("That command needs a signed request from the app, so it can't be sent this way.")
        chat = self.store.get_chat(chat_id)
        if not self.can_see(device, chat):
            return None  # deleted (or never created, or someone else's): don't bring it back
        if device["role"] != "owner" and not self.limits_members and self.member_tools()["limited"]:
            # Limits were set, but this Hermes can't apply them any more (an update removed the step).
            raise MessageRejected("An owner limited what members can use, and this server can't apply that "
                                  "right now, so your message wasn't sent. Ask an owner to update Hermes.")
        refused = self._refused_command(device, text)
        meta: Dict[str, Any] = {"device": device["name"], "client_id": client_id}
        if hidden and text.startswith("/") and not attachments:
            # A command the app sent for a control (the model chip's /model): kept for the record, not shown.
            meta["hidden"] = True
        reply = None
        if quote is not None and not reply_to:
            raise MessageRejected("A quote must name its source reply.")
        if reply_to:
            quoted = self.store.get_message(reply_to)
            if quote is not None:
                from .transcript_quotes import validate_anchor
                current = self.store.get_device(device["id"])
                source_chat = self.store.get_chat(quoted["chat_id"]) if quoted else None
                if (not self.can_see(current, source_chat) or not self.can_see(current, chat)
                        or (source_chat.get("bot") or None) != (chat.get("bot") or None)
                        or (chat.get("bot") or None) != self.bot_name()):
                    raise MessageRejected("This source reply is not available in this bot.")
                try:
                    anchor = validate_anchor(quoted, quote)
                except ValueError as exc:
                    raise MessageRejected(str(exc)) from None
                # A quote is explicit context, never the rest of the original reply/transcript.
                reply = {"id": quoted["id"], "role": "bot", "text": anchor["text"]}
                meta["reply_to"] = {**reply, "quote": anchor}
            else:
                if quoted is None or quoted["chat_id"] != chat_id:
                    raise MessageRejected("The message you replied to no longer exists.")
                reply = {"id": quoted["id"], "role": quoted["role"], "text": quoted["text"][:REPLY_CONTEXT]}
                meta["reply_to"] = {"id": quoted["id"], "role": quoted["role"], "text": _clip(quoted["text"], REPLY_EXCERPT)}
        message_id = new_id()
        files: List[Dict[str, Any]] = []
        if attachments:
            rows = self.store.claim_uploads(attachments, device["id"], chat_id, message_id)
            if rows is None:
                raise MessageRejected("An attachment is missing, expired, or was already sent. Attach it again.")
            meta["attachments"] = [self._upload_public(row) for row in rows]
            files = [{"path": str(self.media_dir / row["id"] / row["name"]), "name": row["name"], "mime": row["mime"],
                      "kind": row["kind"]} for row in rows]
        message = await self.publish(
            lambda: self.store.add_message(chat_id, "user", text, meta=meta, message_id=message_id),
            lambda row: [{"type": "message.new", "chat_id": chat_id, "message": row},
                         {"type": "chat.update", "chat": _client_chat(cast(Dict[str, Any], self.store.get_chat(chat_id)))}])
        if message is None:
            return None
        if refused:
            # Hermes never sees it: members can't change settings or approve through a slash command either.
            await self.post_message(chat_id, f"Only an owner can use {refused}.", role="system", push=False)
            return message
        if self.on_user_message is not None:
            extra: Dict[str, Any] = {}
            if files:
                extra["files"] = files
            if reply:
                extra["reply"] = reply
            try:
                await self.on_user_message(chat, text, device, message, **extra)
            except Exception:
                logger.exception("[winglet] failed to hand message to Hermes")
                await self.post_message(chat_id, "⚠️ Couldn't reach the agent. Check the gateway logs.",
                                        role="system", push=False)
        return message

    def _signed_only_command(self, text: str) -> bool:
        """True for a slash command that needs a signed request (see SIGNED_ONLY_COMMANDS), by name or alias."""
        text = text.strip()
        if not text.startswith("/") or not text[1:].strip():
            return False
        typed = text[1:].split(maxsplit=1)[0].split("@")[0].lower()
        if typed in SIGNED_ONLY_COMMANDS:
            return True
        if self.command_resolver is not None:
            try:
                return (self.command_resolver(typed) or "") in SIGNED_ONLY_COMMANDS
            except Exception:
                return False
        return False

    def _refused_command(self, device: Dict[str, Any], text: str) -> str:
        """The slash command a member typed that's for owners only, or "" when the message may go through."""
        if device.get("role") == "owner" or not text.startswith("/"):
            return ""
        typed = text[1:].split(maxsplit=1)[0].split("@")[0].lower() if text[1:].strip() else ""
        if not typed:
            return ""
        name = typed
        if self.command_resolver is not None:
            try:
                name = self.command_resolver(typed) or ""
            except Exception:
                name = ""
        return "" if name in MEMBER_COMMANDS else f"/{typed}"

    # -- uploads, export, commands ---------------------------------------------------------

    def _upload_public(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """What the app sees about an upload: never the server path."""
        return {"id": row["id"], "name": row["name"], "mime": row["mime"], "kind": row["kind"], "size": row["size"],
                "url": self._upload_url(row["id"], row["name"])}

    async def h_upload(self, request: web.Request) -> web.Response:
        """Receive one file for a chat. It's held for a day until a message attaches it."""
        device = self._require(request)
        chat_id = request.match_info["chat_id"]
        self._visible_chat(device, chat_id)
        day_used = self.store.upload_bytes_since(device["id"], time.time() - 86400)
        day_left = self.device_daily_upload_bytes - day_used - self._upload_reserved.get(device["id"], 0)
        store_left = self.total_upload_bytes - self.store.total_upload_bytes() - sum(self._upload_reserved.values())
        if day_left <= 0:
            return _error(429, "You've reached today's upload limit for this device. Try again tomorrow.")
        if store_left <= 0:
            return _error(507, "The server's upload storage is full. Delete old chats or raise WINGLET_UPLOAD_STORAGE_MB.")
        limit = min(self.max_upload_bytes, day_left, store_left)
        # Hold the allowance for this upload before reading any of the body, so parallel uploads cannot
        # each spend the same remaining bytes. The reservation is released when the request ends.
        self._upload_reserved[device["id"]] = self._upload_reserved.get(device["id"], 0) + limit
        try:
            return await self._receive_upload(request, device, chat_id, limit)
        finally:
            left = self._upload_reserved.get(device["id"], 0) - limit
            if left > 0:
                self._upload_reserved[device["id"]] = left
            else:
                self._upload_reserved.pop(device["id"], None)

    async def _receive_upload(self, request: web.Request, device: Dict[str, Any], chat_id: str,
                              limit: int) -> web.Response:
        try:
            reader = await request.multipart()
        except Exception:
            return _error(400, "expected a multipart upload")
        voice = False
        upload_id = secrets.token_urlsafe(12)
        directory = self.media_dir / upload_id
        try:
            async for part in _parts(reader):
                if part.name == "kind":
                    voice = (await part.text()).strip() == "voice"
                    continue
                if part.name != "file":
                    continue
                # Some clients percent-encode the name (RFC 5987); decode before stripping directories.
                name = uploads.safe_name(unquote(part.filename or ""), "voice-note" if voice else "file")
                directory.mkdir(parents=True, exist_ok=True)
                partial = directory / ".partial"
                size, head = 0, b""
                with open(partial, "wb") as out:
                    while chunk := await part.read_chunk(256 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise _TooLarge()
                        if len(head) < 512:
                            head += chunk[: 512 - len(head)]
                        out.write(chunk)
                if size == 0:
                    raise MessageRejected("That file is empty.")
                mime = uploads.sniff_mime(head, name)
                if voice:
                    mime = uploads.voice_mime(mime)
                partial.rename(directory / name)
                row = self.store.add_upload(upload_id, device["id"], chat_id, name, mime, uploads.kind_of(mime, voice), size)
                return _json({"upload": self._upload_public(row)})
        except _TooLarge:
            shutil.rmtree(directory, ignore_errors=True)
            mb = limit // (1024 * 1024)
            reason = "the per-file limit" if limit == self.max_upload_bytes else "what's left of today's or the server's allowance"
            return _error(413, f"That file is larger than {mb} MB, {reason}.")
        except MessageRejected as exc:
            shutil.rmtree(directory, ignore_errors=True)
            return _error(400, str(exc))
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            logger.warning("[winglet] upload failed", exc_info=True)
            return _error(400, "The upload was interrupted. Try again.")
        return _error(400, "no file in the upload")

    async def h_export(self, request: web.Request) -> web.Response:
        """The whole chat as Markdown, streamed page by page with a documented byte cap.

        A long chat is no longer materialised as one string: each page is read in a worker thread
        and written to the response. Past ``EXPORT_MAX_BYTES`` the download stops with a visible
        marker instead of exhausting the server's memory.
        """
        device = self._require(request)
        chat = self._visible_chat(device, request.match_info["chat_id"])
        bot = self.bot()["title"]
        title = _shown_title(chat)
        safe = uploads.safe_name(f"{title}.md", "chat.md")
        response = web.StreamResponse(headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe)}"})
        response.content_type = "text/markdown"
        response.charset = "utf-8"
        await response.prepare(request)
        written = 0
        truncated = False

        async def emit(text: str) -> bool:
            nonlocal written
            data = text.encode("utf-8")
            if written + len(data) > EXPORT_MAX_BYTES:
                return False
            await response.write(data)
            written += len(data)
            return True

        for line in (f"# {title}", "", f"_Exported from Winglet · {bot}_", ""):
            if not await emit(line + "\n"):
                truncated = True
                break
        cursor: Optional[int] = None
        while not truncated:
            # Forward from the oldest row: a backward cursor emitted the newest page first, so the
            # file was newest-block-first even though each page was ascending.
            page = await asyncio.to_thread(self.store.list_messages_after, chat["id"],
                                           after_position=cursor, limit=EXPORT_PAGE_SIZE)
            if not page:
                break
            for m in page:
                if (m.get("meta") or {}).get("hidden"):
                    continue
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["created_at"]))
                if m["role"] == "system":
                    block = [f"> {m['text']}", ""]
                else:
                    who = bot if m["role"] == "bot" else "You"
                    block = [f"**{who}** · {when}", "", m["text"] or ""]
                    for a in (m.get("meta") or {}).get("attachments") or []:
                        block.append(f"- 📎 {a.get('name', 'attachment')}")
                    block.append("")
                if not await emit("\n".join(block) + "\n"):
                    truncated = True
                    break
            cursor = page[-1]["position"]
        if truncated:
            await response.write(f"\n_Export truncated at the {EXPORT_MAX_BYTES // (1024 * 1024)} MB limit._\n".encode())
        await response.write_eof()
        return response

    # -- goals, search and files ----------------------------------------------------------------

    def _goal_for(self, chat_id: str) -> Optional[Dict[str, Any]]:
        if self.chat_goal is None:
            return None
        try:
            return self.chat_goal(chat_id)
        except Exception:
            logger.debug("[winglet] goal unavailable for %s", chat_id, exc_info=True)
            return None

    async def h_chat_goal(self, request: web.Request) -> web.Response:
        """The goal (/goal) this chat is working toward, if any. Changing it is a /goal message."""
        device = self._require(request)
        chat = self._visible_chat(device, request.match_info["chat_id"])
        return _json({"goal": await asyncio.to_thread(self._goal_for, chat["id"])})

    async def h_task(self, request: web.Request) -> web.Response:
        """The bounded structured task snapshot for one chat: plan, tools, subagents and outcome.

        Only facts Hermes supplied are here; a chat this server has no record for answers null. The
        app pairs this with namespaced ``task.*`` socket events, and uses the snapshot to recover
        after a reconnect.
        """
        device = self._require(request)
        chat_id = str(request.query.get("chat") or "").strip()
        if not chat_id:
            return _error(400, "chat is required")
        self._visible_chat(device, chat_id)
        tracker = self.execution
        if tracker is None:
            return _json({"available": False, "snapshot": None, "capabilities": {"subagent_stop": False}})
        return _json({"available": True, "snapshot": tracker.snapshot(chat_id),
                      "capabilities": tracker.capabilities()})

    async def h_goals(self, request: web.Request) -> web.Response:
        """Every chat you can see that has a goal, for the home screen."""
        device = self._require(request)
        if self.chat_goal is None:
            return _json({"goals": []})
        chats = self.visible_chats(device)

        def collect():
            out = []
            for chat in chats:
                goal = self._goal_for(chat["id"])
                if goal is not None:
                    out.append({"chat_id": chat["id"], "title": _shown_title(chat), "goal": goal})
            return out
        goals = await asyncio.to_thread(collect)
        order = {"active": 0, "paused": 1, "done": 2}
        goals.sort(key=lambda g: (order.get(g["goal"]["status"], 3), -(g["goal"].get("last_turn_at") or 0)))
        return _json({"goals": goals})

    async def h_search(self, request: web.Request) -> web.Response:
        """Messages in your chats that contain the words, newest first, with the matching part."""
        device = self._require(request)
        query = " ".join((request.query.get("q") or "").split())[:200]
        if len(query) < 2:
            return _json({"results": [], "next_before": None})
        project_id = (request.query.get("project_id") or "").strip()
        if project_id:
            try:
                allowed = set(self.projects.project_chat_ids(device, project_id, _BOT.get()))
            except ProjectError as exc:
                return _error(exc.status, str(exc))
            chats = {c["id"]: c for c in self.visible_chats(device) if c["id"] in allowed}
        else:
            chats = {c["id"]: c for c in self.visible_chats(device)}
        before: Optional[int] = None
        raw_before = (request.query.get("before_position") or "").strip()
        if raw_before:
            try:
                before = max(1, int(raw_before))
            except ValueError:
                return _error(400, "before_position must be a whole number.")
        # The LIKE scan is bounded and runs off the event loop; the response gains an additive
        # next_before cursor while keeping the results array the app already parses.
        found, next_before = await asyncio.to_thread(
            self.store.search_page, query, list(chats), limit=60, before_position=before)
        results = [{"message": {k: m[k] for k in ("id", "chat_id", "role", "created_at", "position")},
                    "chat": {"id": m["chat_id"], "title": _shown_title(chats[m["chat_id"]]), "kind": chats[m["chat_id"]]["kind"]},
                    "snippet": _snippet(m["text"], query)} for m in found]
        return _json({"results": results, "next_before": next_before})

    async def h_chat_files(self, request: web.Request) -> web.Response:
        """Everything shared in a chat, both ways, newest first."""
        device = self._require(request)
        chat = self._visible_chat(device, request.match_info["chat_id"])
        return _json({"files": self.store.chat_attachments(chat["id"])})

    # -- workspace checkpoints: Hermes's snapshots of the folder it works in ---------------------
    #
    # Owners only: a checkpoint names files on the server and a restore changes them. Reading is a
    # plain owner request; restoring is a signed owner action and never part of the offline outbox.

    def _checkpoints(self) -> "checkpoints_api.CheckpointService":
        if self.checkpoints is None:
            raise web.HTTPNotFound(text=json.dumps({"error": "This server can't show checkpoints."}),
                                   content_type="application/json")
        return self.checkpoints

    @staticmethod
    def _checkpoint_refusal(exc: "checkpoints_api.CheckpointError") -> web.Response:
        payload: Dict[str, Any] = {"error": str(exc), **exc.extra}
        if exc.needs:
            payload["needs"] = exc.needs
        return _json(payload, status=exc.status)

    async def h_checkpoints(self, request: web.Request) -> web.Response:
        """The workspace's checkpoints, with the exact folder and whether restoring is possible."""
        self._require(request)
        service = self._checkpoints()
        try:
            return _json(await service.listing())
        except checkpoints_api.CheckpointError as exc:
            return self._checkpoint_refusal(exc)
        except Exception:
            logger.warning("[winglet] could not list checkpoints", exc_info=True)
            return _error(502, "Hermes couldn't read its checkpoints just now. Try again.")

    async def h_checkpoint(self, request: web.Request) -> web.Response:
        """One checkpoint: what changed since, bounded, with the revision a restore must match."""
        self._require(request)
        service = self._checkpoints()
        try:
            return _json(await service.preview(request.match_info["hash"]))
        except checkpoints_api.CheckpointError as exc:
            return self._checkpoint_refusal(exc)
        except Exception:
            logger.warning("[winglet] could not preview a checkpoint", exc_info=True)
            return _error(502, "Hermes couldn't read those changes just now. Try again.")

    async def h_checkpoint_restore(self, request: web.Request) -> web.Response:
        """Put the workspace back as it was at a checkpoint, after it was previewed and signed for."""
        device = self._require(request)
        service = self._checkpoints()
        body = await self._body(request)
        # A safe restore is the default; anything but an explicit JSON false keeps it safe.
        safe = body.get("safe", True)
        if not isinstance(safe, bool):
            safe = True
        try:
            result = await service.restore(
                request.match_info["hash"], revision=str(body.get("revision") or ""),
                safe=safe, operation_id=str(body.get("operation_id") or ""),
                device=device["name"])
        except checkpoints_api.CheckpointError as exc:
            self.audit("checkpoint.restore", device, f"refused: {exc}", outcome="refused")
            return self._checkpoint_refusal(exc)
        except Exception:
            logger.warning("[winglet] could not restore a checkpoint", exc_info=True)
            return _error(502, "Hermes couldn't restore that checkpoint just now.")
        if result.get("ok"):
            self.audit("checkpoint.restore", device, result.get("message") or "restored a checkpoint")
        else:
            self.audit("checkpoint.restore", device, f"failed: {result.get('error') or 'unknown error'}",
                       outcome="failed")
        # Other owners' phones refresh their list; members never receive checkpoint events.
        await self.broadcast({"type": "checkpoint.restored", "bot": _BOT.get(), "at": time.time(),
                              "result": result, "by": device["name"]})
        return _json({"result": result})

    async def h_screen_frame(self, request: web.Request) -> web.Response:
        """One JPEG of the agent's current browser page, only while screen_watch is on."""
        device = self._require(request)
        if self.screen is None:
            return _error(404, "Live screen is off.")
        frame, reason = await asyncio.to_thread(self.screen.capture_frame)
        if frame is None:
            return _error(503, reason or "The browser screen isn't available.")
        return web.Response(body=frame["jpeg"], content_type="image/jpeg",
                            headers={"Cache-Control": "no-store", "X-Winglet-Screen": "1"})

    async def h_screen_input(self, request: web.Request) -> web.Response:
        """Apply one click, scroll, type or key action to the agent's page."""
        device = self._require(request)
        if self.screen is None:
            return _error(404, "Live screen is off.")
        body = await self._body(request)
        ok, reason = await asyncio.to_thread(self.screen.dispatch_input, body)
        if not ok:
            return _error(400, reason or "That input wasn't accepted.")
        return _json({"ok": True})

    async def h_commands(self, request: web.Request) -> web.Response:
        """Slash commands this Hermes accepts from the app, with their hints."""
        device = self._require(request)
        commands: List[Dict[str, Any]] = []
        if self.commands_provider is not None:
            try:
                commands = list(self.commands_provider() or [])
            except Exception:
                logger.debug("[winglet] command list unavailable", exc_info=True)
        commands = commands or _DEFAULT_COMMANDS
        if device["role"] != "owner":
            commands = [c for c in commands if not self._refused_command(device, str(c.get("cmd") or ""))]
        return _json({"commands": commands})

    async def h_push_prefs(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json({"prefs": self.store.get_push_prefs(device["id"]),
                      "options": self.push_options(device)})

    async def h_push_prefs_put(self, request: web.Request) -> web.Response:
        """This device's notification preferences: muted chats and quiet hours."""
        device = self._require(request)
        body = await self._body(request)
        try:
            prefs = _clean_push_prefs(body.get("prefs") if isinstance(body.get("prefs"), dict) else body)
        except ValueError as exc:
            return _error(400, str(exc))
        return _json({"prefs": self.store.set_push_prefs(device["id"], prefs)})

    async def h_shade_approvals(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json({"shade_approvals": bool(device.get("shade_approvals")),
                      "epoch": int(device.get("shade_epoch") or 0),
                      "can_enable": device["role"] == "owner" and bool(device.get("verified"))})

    async def h_shade_approvals_put(self, request: web.Request) -> web.Response:
        """Owner-only, signed switch for answering approvals from the notification shade."""
        device = self._require(request)
        if device["role"] != "owner":
            return _error(403, "Only an owner can change this setting.")
        if not device.get("verified"):
            return _json({"error": VERIFY_FIRST, "needs": "verify"}, status=403)
        body = await self._body(request)
        enabled = body.get("shade_approvals")
        if type(enabled) is not bool:
            return _error(400, "shade_approvals must be a boolean")
        updated = self.store.set_shade_approvals(device["id"], enabled)
        if updated is None:
            return _error(404, "no such device")
        self.audit("shade.approvals", device, "on" if enabled else "off")
        return _json({"shade_approvals": bool(updated["shade_approvals"]),
                      "epoch": int(updated["shade_epoch"]),
                      "can_enable": updated["role"] == "owner" and bool(updated["verified"])})

    # -- inbox ---------------------------------------------------------------------------

    async def h_inbox(self, request: web.Request) -> web.Response:
        device = self._require(request)
        status = request.query.get("status") or None
        if status == "pending":
            items = self.store.pending_items()
        elif status:
            items = self.store.list_inbox(status=status)
        else:
            # Everything still waiting for an answer, however old, plus recent history.
            pending = self.store.pending_items()
            seen = {i["id"] for i in pending}
            items = pending + [i for i in self.store.list_inbox() if i["id"] not in seen]
        chats = {c["id"]: c for c in self.store.list_chats(bot=_BOT.get())}
        items = [i for i in items if self.can_see(device, chats.get(i["chat_id"]))]
        return _json({"items": items, "pending": self.pending_for(device)})

    def _chat_bypass_key(self, chat_id: str) -> Optional[str]:
        """The Hermes session key an ordinary chat maps to, or None (Rooms, Reports, unknown chats,
        or a server whose Hermes has no per-session bypass)."""
        chat = self.store.get_chat(chat_id)
        if self.chat_approval_bypass is None or not chat or chat.get("kind") != "chat":
            return None
        return self.chat_approval_bypass.session_key(chat_id) or None

    async def h_chat_bypass_get(self, request: web.Request) -> web.Response:
        key = self._chat_bypass_key(request.match_info["chat_id"])
        if not key:
            return _error(404, "chat or approval bypass unavailable")
        return _json({"enabled": self.chat_approval_bypass.is_enabled(key)})

    async def h_chat_bypass_delete(self, request: web.Request) -> web.Response:
        chat_id = request.match_info["chat_id"]
        # Same lock as card answers: a turn-off can't interleave with a turn-on from an answer.
        async with self._inbox_response_lock:
            key = self._chat_bypass_key(chat_id)
            if not key:
                return _error(404, "chat or approval bypass unavailable")
            was_on = self.chat_approval_bypass.is_enabled(key)
            self.chat_approval_bypass.disable(key)
            self.audit("approval_bypass.off", self._require(request),
                       f"chat {chat_id}" if was_on else f"chat {chat_id} (already off)")
        return _json({"enabled": False})

    async def h_local_send(self, request: web.Request) -> web.Response:
        """A script on this machine posts one bot message into an existing chat (see plugin/local_send.py).

        Public in ROUTE_POLICY because it does its own check: loopback only, no proxy headers, and a token that
        only a reader of the 0600 token file has. Off (404) unless the gateway turned it on at start.
        """
        auth = request.headers.get("Authorization", "")
        tunnel_host = self.tunnel_host if self.connection.get("mode") == "quick" else None
        problem = local_send.request_problem(request.remote, request.headers,
                                             auth[7:].strip() if auth.lower().startswith("bearer ") else "",
                                             self.local_send_token,
                                             tunnel_host=tunnel_host)
        if problem == "off":
            return _error(404, "Not found.")
        if problem:
            logger.warning("[winglet] refused a local send: %s", problem)
            return _error(403, "Not allowed.")
        body = await self._body(request)
        notify = body.get("notify", True)
        chat_id = body.get("chat_id")
        if not isinstance(notify, bool) or not isinstance(chat_id, str) or not chat_id.strip():
            return _error(400, "chat_id (a string) and notify (true or false) are needed.")
        try:
            text = local_send.clean_text(body.get("text"))
        except local_send.Refused as exc:
            return _error(exc.status, str(exc))
        if not local_send.rate_ok():    # counted only for a well-formed post, so bad requests can't use up the cap
            return _error(429, "Too many local-send posts. Wait a minute.")
        message = await self.post_message(chat_id.strip(), text, push=notify, existing_only=True,
                                          meta={"origin": "local-send"})
        if message is None:
            return _error(404, "No such chat. Nothing was posted, and no chat was created.")
        logger.info("[winglet] local send posted %d characters to chat %s", len(text), chat_id.strip()[:40])
        return _json({"ok": True, "message_id": message["id"]})

    async def h_inbox_respond(self, request: web.Request) -> web.Response:
        item_id = request.match_info["item_id"]
        body = await self._body(request)
        choice = str(body.get("choice") or request.query.get("choice") or "")
        answer = body.get("answer")
        allow_all = body.get("allow_all", False)
        if not isinstance(allow_all, bool):
            return _error(400, "allow_all must be a boolean")
        device = self._device(request)
        if allow_all and (device is None or device["role"] != "owner"):
            return _error(403, "Only an owner can disable approvals.")
        item = self.store.get_inbox(item_id)
        shade_device = None
        if device is None:
            # No bearer token: this is a notification action. Decline links predate shade approvals
            # and stay valid. Approve needs a live, single-use shade token tied to this device.
            sig = str(body.get("sig") or request.query.get("sig") or "")
            if choice not in ("once", "deny"):
                return _error(400, "That choice isn't available from a notification.")
            legacy_deny = choice == "deny" and hmac.compare_digest(
                sig, self.action_signature(item_id, choice))
            if not legacy_deny:
                token = self.store.take_shade_token(item_id, choice, sig)
                if token is None or item is None or item["kind"] != "approval":
                    return _error(401, "That notification action has expired or was already used.")
                shade_device = self.store.get_device(token["device_id"])
                token_device = shade_device
                if token_device is None or token_device["role"] != "owner":
                    return _error(403, "Only an owner can approve or deny commands.")
                if choice == "once" and not token_device["shade_approvals"]:
                    return _error(403, "Approvals from the notification shade are off.")
                if int(token_device["shade_epoch"]) != int(token["epoch"]):
                    return _error(403, "That notification is out of date. Open the card to answer it.")
        if device is not None and (allow_all or (item and item["kind"] == "approval" and choice != "deny")):
            if device["role"] != "owner":
                return _error(403, "Only an owner can approve or deny commands. It's waiting in their inbox.")
            problem = await self._signature_problem(request, device)
            if problem:
                needs = {"needs": "verify"} if problem in (VERIFY_FIRST, BAD_SIGNATURE) else {}
                return _json({"error": problem, **needs}, status=403)
        try:
            ok, item = await self.respond(item_id, choice=choice, answer=answer, device=device,
                                          allow_all=allow_all, chat_id=body.get("chat_id"),
                                          channel="card" if device is not None else "shade",
                                          audit_device=shade_device)
        except Forbidden as exc:
            return _error(403, str(exc))
        if item is None:
            return _error(404, "no such item")
        return _json({"ok": ok, "item": item}, status=200 if ok else 409)

    async def respond(self, item_id: str, *, choice: str = "", answer: Any = None,
                      device: Optional[Dict[str, Any]] = None, allow_all: bool = False,
                      chat_id: Optional[str] = None, channel: str = "",
                      audit_device: Optional[Dict[str, Any]] = None) -> tuple[bool, Optional[Dict]]:
        """Serialize card answers so only the winner may change bypass state."""
        async with self._inbox_response_lock:
            return await self._respond_locked(item_id, choice=choice, answer=answer, device=device,
                                              allow_all=allow_all, chat_id=chat_id, channel=channel,
                                              audit_device=audit_device)

    async def _respond_locked(self, item_id: str, *, choice: str, answer: Any,
                              device: Optional[Dict[str, Any]], allow_all: bool,
                              chat_id: Optional[str], channel: str = "",
                              audit_device: Optional[Dict[str, Any]] = None) -> tuple[bool, Optional[Dict]]:
        item = self.store.get_inbox(item_id)
        if item is None or (device is not None and not self.can_see(device, self.store.get_chat(item["chat_id"]))):
            return False, None
        if item["status"] != "pending":
            return False, item
        if item["kind"] == "approval" and device is not None and device["role"] != "owner":
            raise Forbidden("Only an owner can approve or deny commands. It's waiting in their inbox.")
        bypass_key = None
        if allow_all:
            # "Allow everything in this chat": only a one-time approval of an ordinary card. The
            # session is the stored card's, and must be the one Hermes files that chat under now. The
            # app must name the chat it showed the confirm for; it is a required cross-check only.
            if (device is None or device["role"] != "owner" or item["kind"] != "approval"
                    or choice != "once" or item["payload"].get("smart_denied") is not False
                    or not isinstance(chat_id, str) or chat_id != item["chat_id"]):
                return False, item
            bypass_key = self._chat_bypass_key(item["chat_id"])
            if not bypass_key or item["payload"].get("session_key") != bypass_key:
                return False, item
        # Permission checks above use device (None for shade), but the trail must name the phone
        # whose token was actually used.
        actor = audit_device or device
        ok = False
        if item["kind"] == "approval":
            if choice not in (item["payload"].get("choices") or []):
                return False, item
            ok = bool(self.on_approval and await self.on_approval(item, choice))
            resolution = choice
            if ok:
                # Only after Hermes accepted this answer: a lost race or an expired request never
                # turns the bypass on. Hermes wakes the worker inside resolve, so a command that
                # arrives before this line still gets an ordinary card (fails closed; see APPROVALS.md).
                if bypass_key and not self.chat_approval_bypass.is_enabled(bypass_key):
                    self.chat_approval_bypass.enable(bypass_key)
                    self.audit("approval_bypass.on", actor, f"chat {item['chat_id']}")
                self.audit("approval", actor, f"{choice}: {_clip(item['payload'].get('command') or item['title'], 120)}")
        elif item["kind"] == "question":
            if isinstance(answer, list):  # multi-select: the labels the user ticked
                picked = [str(a).strip() for a in answer if str(a).strip()]
                if not picked:
                    return False, item
                reply: Any = picked
                resolution = ", ".join(picked)
            else:
                reply = resolution = str(answer if answer is not None else choice).strip()
                if not reply:
                    return False, item
            ok = bool(self.on_answer and await self.on_answer(item, reply))
        else:  # results are simply acknowledged
            ok, resolution = True, "seen"
        item = await self.publish(
            lambda: self.store.resolve_inbox(item_id, "resolved" if ok else "expired",
                                             resolution if ok else "", channel),
            lambda row: {"type": "inbox.update", "item": row, "pending": self.store.pending_count()})
        return ok, item or self.store.get_inbox(item_id)

    async def expire_item(self, item_id: str, note: str = "") -> Optional[Dict[str, Any]]:
        """Mark a pending card dead (its request ended without an answer from Winglet)."""
        return await self.publish(
            lambda: self.store.resolve_inbox(item_id, "expired", note[:500]),
            lambda row: {"type": "inbox.update", "item": row, "pending": self.store.pending_count()})

    async def add_inbox(self, kind: str, chat_id: str, title: str, body: str, payload: Dict[str, Any], *,
                        push: bool = True) -> Optional[Dict[str, Any]]:
        # Results are informational: they land in the inbox history but never count as "needs you".
        status = "resolved" if kind == "result" else "pending"
        item = await self.publish(
            lambda: self.store.add_inbox(kind, chat_id, title, body, payload, status=status),
            lambda row: {"type": "inbox.new", "item": row, "pending": self.store.pending_count()})
        if item is None:
            logger.debug("[winglet] discarded inbox item for deleted chat %s", chat_id)
            return None
        if push:
            await self.push_now(self._inbox_notification(item), tag=f"inbox-{item['id']}",
                                urgency="normal" if kind == "result" else "high", item=item)
        return item

    def _inbox_notification(self, item: Dict[str, Any]) -> Dict[str, Any]:
        chat = self.store.get_chat(item["chat_id"]) or {}
        with self._bot_context(chat.get("bot") or None):
            bot = self.bot()["title"]
        server = self.server_id() + (f"~{chat['bot']}" if chat.get("bot") else "")
        # Tapping it opens exactly this card in the app.
        url = f"/inbox?server={quote(server, safe='')}&item={quote(item['id'], safe='')}"
        body = item["body"]
        if item["kind"] == "approval":
            # The shade may offer Approve, so the whole command and its description must be visible
            # before the buttons are reachable. Never clip an approval body.
            payload = item.get("payload") or {}
            command = str(payload.get("command") or body or "")
            description = str(payload.get("description") or "")
            body = command + (f"\n\n{description}" if description and description not in command else "")
        else:
            body = _clip(body, 180)
        return {"title": f"{bot} · {item['title']}", "body": body,
                "url": url, "kind": item["kind"], "item_id": item["id"],
                "chat_id": item["chat_id"], "chat_title": chat.get("title", "")}

    def _shade_notification(self, note: Dict[str, Any], item: Dict[str, Any],
                            device: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Per-device approval payload: choices plus short-lived signatures for the shade."""
        payload = item.get("payload") or {}
        offered = [c for c in (payload.get("choices") or []) if c in ("once", "deny")]
        sigs: Dict[str, str] = {}
        epoch = int((device or {}).get("shade_epoch") or 0)
        expires = time.time() + SHADE_TOKEN_TTL
        if device and device.get("shade_approvals") and "once" in offered:
            sig = self.action_signature(item["id"], "once", epoch)
            self.store.issue_shade_token(device["id"], item["id"], "once", sig, expires)
            sigs["once"] = sig
        if "deny" in offered:
            # Decline is always available, and keeps the original item:deny link so old links work.
            sigs["deny"] = self.action_signature(item["id"], "deny")
        out = {**note, "choices": list(sigs), "sig": sigs}
        if "once" in sigs:
            out["shade_expires"] = int(expires)
        return out

    # -- outbound (called by the adapter) ------------------------------------------------------

    async def post_message(self, chat_id: str, text: str, *, role: str = "bot", status: str = "final",
                           meta: Optional[Dict[str, Any]] = None, push: bool = True,
                           existing_only: bool = False) -> Optional[Dict[str, Any]]:
        """``existing_only``: refuse (None) unless the chat already exists. add_message would otherwise create it."""
        if not push:
            meta = {**(meta or {}), "notify": False}
        def write() -> Optional[Dict[str, Any]]:
            row = self.store.add_message(chat_id, role, text, status=status, meta=meta, existing_only=existing_only)
            if row is not None and push and self._notifiable(row):
                self.store.note_reply(chat_id, row["position"])
            return row

        message = await self.publish(
            write,
            lambda row: [{"type": "message.new", "chat_id": chat_id, "message": row},
                         {"type": "chat.update", "chat": _client_chat(cast(Dict[str, Any], self.store.get_chat(chat_id)))}])
        if message is None:
            logger.debug("[winglet] discarded output for deleted chat %s", chat_id)
            return None
        if push and self._notifiable(message):
            self.schedule_push(chat_id, message["id"], final=status == "final")
        return message

    async def edit_message(self, message_id: str, text: str, *, final: bool = False) -> Optional[Dict[str, Any]]:
        def write() -> Optional[Dict[str, Any]]:
            row = self.store.update_message(message_id, text, status="final" if final else "streaming")
            if row is not None and final and self._notifiable(row):
                self.store.note_reply(row["chat_id"], row["position"])
            return row

        def events(row: Dict[str, Any]) -> Any:
            update = {"type": "message.update", "chat_id": row["chat_id"], "message": row}
            if not (final and self._notifiable(row)):
                return update
            return [update, {"type": "chat.update", "chat": _client_chat(cast(Dict[str, Any], self.store.get_chat(row["chat_id"])))}]

        message = await self.publish(write, events)
        if message is None:
            return None
        if self._notifiable(message):
            self.schedule_push(message["chat_id"], message_id, final=final)
        return message

    async def delete_message(self, message_id: str) -> bool:
        files = self.store.message_uploads(message_id)
        gone = await self.publish(
            lambda: self.store.delete_message(message_id, self._notifiable),
            lambda row: [{"type": "message.delete", "chat_id": row["chat_id"], "message_id": message_id},
                         {"type": "chat.update", "chat": _client_chat(cast(Dict[str, Any], self.store.get_chat(row["chat_id"])))}])
        if gone is None:
            return False
        await asyncio.to_thread(lambda: [self._remove_upload(row) for row in files])
        return True

    def busy_chats(self) -> List[str]:
        """This bot's chats with a reply running now, by name. A workspace restore waits for them."""
        names = []
        for chat_id in self._typing:
            chat = self.store.get_chat(chat_id)
            if chat is not None and (chat.get("bot") or None) == _BOT.get():
                names.append(str(_shown_title(chat) or chat_id))
        return sorted(names)

    async def set_typing(self, chat_id: str, on: bool) -> None:
        """``on`` is re-sent every few seconds while the agent works; the app expires it after ~8s."""
        if not on and chat_id not in self._typing:
            return
        (self._typing.add if on else self._typing.discard)(chat_id)
        await self.broadcast({"type": "typing", "chat_id": chat_id, "on": on})
        if not on:
            # A turn ended: anything still marked as streaming (e.g. a tool-progress bubble) is done.
            for message in self.store.streaming_messages(chat_id):
                await self.edit_message(message["id"], message["text"], final=True)

    def add_media(self, path: str, name: Optional[str] = None) -> Dict[str, Any]:
        """Copy a local file the agent produced into Winglet's media store; returns an attachment."""
        src = Path(path)
        name = Path(name or src.name).name or "file"
        media_id = secrets.token_urlsafe(12)
        dest_dir = self.media_dir / media_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest_dir / name)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        kind = "image" if mime in INLINE_IMAGE_TYPES else mime.split("/")[0] if mime.split("/")[0] in (
            "audio", "video") else "file"
        # Agent media is not attached to a message row, so its URL gets an expiry.
        return {"url": self._agent_media_url(media_id, name), "name": name,
                "mime": mime, "kind": kind, "size": (dest_dir / name).stat().st_size}

    def _upload_url(self, media_id: str, name: str) -> str:
        return f"/api/media/{media_id}/{quote(name)}?sig={self.media_signature(media_id)}"

    def _agent_media_url(self, media_id: str, name: str) -> str:
        expires = int(time.time()) + MEDIA_KEEP_SECONDS
        return f"/api/media/{media_id}/{quote(name)}?exp={expires}&sig={self.media_signature(media_id, expires)}"

    def media_signature(self, media_id: str, expires: Optional[int] = None) -> str:
        key = self.store.secret("media_key").encode()
        value = f"{media_id}:{int(expires)}" if expires is not None else media_id
        return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()[:32]

    async def h_media(self, request: web.Request) -> web.StreamResponse:
        media_id, name = request.match_info["media_id"], request.match_info["name"]
        sig = request.query.get("sig", "")
        upload = self.store.get_upload(media_id)
        if (self.media_dir / media_id / REVOKED_MARKER).exists():
            return _error(404, "not found")  # deleted, even if the files outlived the row
        # The file must live inside this upload's own folder: a name such as "../<other id>/x" cannot reach
        # another upload through this upload's signed link.
        upload_dir = (self.media_dir / media_id).resolve()
        path = (upload_dir / name).resolve()
        inside = upload_dir.parent == self.media_dir.resolve() and upload_dir in path.parents
        try:
            mtime = path.stat().st_mtime if inside else None
        except OSError:
            mtime = None
        valid = False
        if sig:
            expires_text = request.query.get("exp", "")
            if expires_text:
                try:
                    expires = int(expires_text)
                except ValueError:
                    expires = 0
                valid = expires >= int(time.time()) and hmac.compare_digest(
                    sig, self.media_signature(media_id, expires))
            elif hmac.compare_digest(sig, self.media_signature(media_id)):
                # Upload links have no expiry: their row and deletion revoke them.
                # Agent media predating expiry links is accepted only while its file
                # is still inside the retention window.
                valid = upload is not None or (mtime is not None and
                                               mtime >= time.time() - MEDIA_KEEP_SECONDS)
        if not valid:
            device = self._require(request)  # older links used the device token
            # A token proves a paired device, not that it may see this chat's files.
            if upload is not None and not self.can_see(device, self.store.get_chat(upload["chat_id"])):
                return _error(404, "not found")
        if not inside or not path.is_file():
            return _error(404, "not found")
        # Uploads were sniffed on arrival; never trust a file's extension over its bytes.
        mime = upload["mime"] if upload else mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        inline = mime in INLINE_IMAGE_TYPES or mime.startswith(("audio/", "video/"))
        # Agent output is untrusted: an HTML or SVG file must never run as part of the app's origin.
        # Anything that isn't plain media downloads, and the sandbox CSP neuters it even if opened.
        headers = {
            "Cache-Control": "private, max-age=86400",
            "Content-Type": mime if inline else "application/octet-stream",
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(path.name)}",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        }
        return web.FileResponse(path, headers=headers)

    # -- websocket -------------------------------------------------------------------------

    async def h_ws(self, request: web.Request) -> web.StreamResponse:
        query_token = request.query.get("token") or ""
        header_token = request.headers.get("Authorization", "").partition(" ")[2]
        legacy = bool(query_token) or request.headers.get("Authorization", "").lower().startswith("bearer ")
        device = self.store.device_for_token(query_token or header_token) if legacy else None
        socket_token = query_token or header_token
        if legacy and device is None:
            return _error(401, "not paired")
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=1024 * 1024)
        await ws.prepare(request)
        if device is None:
            # Current apps authenticate in the first frame, so the token never appears in a URL that a
            # proxy or tunnel might log.
            try:
                first = await ws.receive(timeout=10)
                data = json.loads(first.data) if first.type == WSMsgType.TEXT else {}
            except (asyncio.TimeoutError, ValueError, TypeError):
                data = {}
            if isinstance(data, dict) and data.get("type") == "auth":
                socket_token = str(data.get("token") or "")
                device = self.store.device_for_token(socket_token)
            if device is None:
                await ws.close(code=4401, message=b"not paired")
                return ws
        bot, problem = self._requested_bot(request, device)
        if problem is not None:
            await ws.close(code=4404, message=b"no such bot")
            return ws
        if device.get("role") == "owner":
            await asyncio.to_thread(self.bots_state)
            await self.refresh_bot_activity()
        hello_ready = asyncio.Event()
        hello: Optional[Dict[str, Any]] = None
        try:
            async with self._publish_lock:
                meta = {"device": device, "bot": bot, "auth_token": socket_token,
                        "hello_ready": hello_ready, "send_lock": asyncio.Lock(), "hello_queue": []}
                self._sockets[ws] = meta
                with self._bot_context(bot):
                    # The stream head is read before the snapshot below on purpose: an event committed
                    # after this point is either after the watermark (and sent live, because the socket
                    # is registered already) or in the resume reply. Read afterwards, an event could
                    # fall between the snapshot and the watermark and be lost.
                    stream = {"epoch": self.events.epoch(), "watermark": self.events.head(bot),
                              **self.events.retention(), "scope": self._replay_scope(device)}
                    hello = {"type": "hello", "server_id": self.server_id(), "bot": self.bot(), "device": device,
                             "me": self.me(device), **self.about(), "chats": self.visible_chats(device),
                             "typing": sorted(c for c in self._typing if self._in_bot(c)
                                              and self.can_see(device, self.store.get_chat(c))),
                             "pending": self.pending_for(device), "paused": self.paused_for(device),
                             "projects": self.projects.snapshot(device, bot), "event_stream": stream}
                    if device.get("role") == "owner" and bot is None:
                        listing = self.bots_state()
                        if listing.get("known", True):
                            hello["bots"] = listing["bots"]
                    if device.get("role") == "owner" and self.activity_provider is not None:
                        hello["bot_activity"] = self._bot_activity
            # The hello tells the phone what the stream cursor means, so it goes first. Sending it
            # outside the publish lock keeps one slow handshake from holding up every other socket;
            # broadcasts for this socket queue until this path flushes them.
            try:
                await asyncio.wait_for(ws.send_json(hello), timeout=SOCKET_SEND_TIMEOUT)
            except Exception:
                async with self._publish_lock:
                    self._sockets.pop(ws, None)
                with contextlib.suppress(Exception):
                    await ws.close(code=1013, message=b"resync required")
                return ws
            send_lock = meta["send_lock"]
            async with send_lock:
                # Set the flag while holding the per-socket lock: a broadcast either sees false
                # and queues, or waits here and sends after the queue has been flushed.
                hello_ready.set()
                queued = meta.pop("hello_queue", [])
                for text in queued:
                    try:
                        await asyncio.wait_for(ws.send_str(text), timeout=SOCKET_SEND_TIMEOUT)
                    except Exception:
                        async with self._publish_lock:
                            self._sockets.pop(ws, None)
                        with contextlib.suppress(Exception):
                            await ws.close(code=1013, message=b"resync required")
                        return ws
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                with self._bot_context(bot):
                    await self._on_ws(ws, device, data)
        finally:
            if self.phone_tools is not None:
                await self.phone_tools.socket_closed(ws)
            self._sockets.pop(ws, None)
        return ws

    async def _on_ws(self, ws: web.WebSocketResponse, device: Dict[str, Any], data: Dict[str, Any]) -> None:
        meta = self._sockets.get(ws, {})
        device = self.store.device_for_token(meta["auth_token"]) if meta.get("auth_token") else self.store.get_device(device["id"])
        if device is None or (_BOT.get() is not None and device.get("role") != "owner"):
            await ws.close(code=4401, message=b"unpaired")
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if self.phone_tools is not None and isinstance(kind, str) and kind.startswith(("phone_tool.", "phone_tools.")):
            await self.phone_tools.event(ws, device, _BOT.get() or "", data)
            return
        if kind == "ping":
            await ws.send_json({"type": "pong", "t": data.get("t")})
        elif kind == "message.send":
            if device["role"] == "owner" and self._signed_only_command(str(data.get("text") or "")):
                await ws.send_json({"type": "error", "message": "Send that command from the app using signed HTTP."})
                return
            with contextlib.suppress(MessageRejected):
                await self.user_message(device, str(data.get("chat_id") or ""), str(data.get("text") or ""),
                                        str(data.get("client_id") or ""))
        elif kind == "inbox.respond":
            item = self.store.get_inbox(str(data.get("id") or ""))
            if item and item["kind"] == "approval" and str(data.get("choice") or "") != "deny":
                await ws.send_json({"type": "error", "message": "Approve from the app using signed HTTP."})
                return
            try:
                await self.respond(str(data.get("id") or ""), choice=str(data.get("choice") or ""),
                                   answer=data.get("answer"), device=device)
            except Forbidden as exc:
                await ws.send_json({"type": "error", "message": str(exc)})
        elif kind == "presence":
            self._sockets[ws]["visible"] = bool(data.get("visible", True))
            if self.phone_tools is not None and not self._sockets[ws]["visible"]:
                await self.phone_tools.socket_closed(ws)
        elif kind == "resume":
            await self._resume(ws, device, data)

    def _shape(self, device: Dict[str, Any], event: Dict[str, Any],
               pending: Optional[int] = None) -> Dict[str, Any]:
        """The per-device parts of a shared event: a member's own count and no owner-only pause note.

        Used on both paths (live broadcast and replay), because a journal row is stored once per bot
        and the count and the pause reason differ per device.
        """
        out = event
        if pending is not None:
            out = {**out, "pending": pending}
        if out.get("type") == "system.paused" and device.get("role") != "owner":
            out = {**out, "paused": self._member_pause(out.get("paused"))}
        return out

    def _replay_scope(self, device: Dict[str, Any]) -> str:
        value = json.dumps([self.server_id(), _BOT.get(), device["id"], device.get("role")])
        return hashlib.sha256(value.encode()).hexdigest()[:32]

    async def _resume(self, ws: web.WebSocketResponse, device: Dict[str, Any], data: Dict[str, Any]) -> None:
        """Answer a phone's "what did I miss": events after its cursor, or why it must snapshot.

        The device row was refreshed by ``_on_ws`` for this frame, so a role change or an unpair is
        already in force when the retained rows are filtered.
        """
        chats: Dict[str, Optional[Dict[str, Any]]] = {}
        if data.get("scope") != self._replay_scope(device):
            await ws.send_json({"type": "resume", "ok": False, "reason": "cursor",
                                "epoch": self.events.epoch(), "watermark": self.events.head(_BOT.get())})
            return
        reply = self.events.replay(
            _BOT.get(), after=data.get("cursor"), epoch=data.get("epoch"),
            visible=lambda event: self._event_visible(device, event, chats),
            page=data.get("limit") if isinstance(data.get("limit"), int) else None)
        if reply.get("events"):
            latest = self.pending_for(device)
            shaped = []
            for event in reply["events"]:
                # Retained notifications never resurrect old/deleted message text or an answered card.
                # Their sequence is historical; their authoritative content is current.
                if event.get("type") in {"message.new", "message.update"}:
                    message_id = (event.get("message") or {}).get("id")
                    current = self.store.get_message(message_id) if message_id else None
                    event = ({**event, "message": current} if current else
                             {"type": "message.delete", "chat_id": event.get("chat_id"),
                              "message_id": message_id, "event_seq": event["event_seq"]})
                elif event.get("type") == "chat.update":
                    previous = event.get("chat") or {}
                    current = self.store.get_chat(previous.get("id"))
                    event = ({**event, "chat": _client_chat(current)} if current else
                             {"type": "chat.delete", "chat_id": previous.get("id"),
                              "owner_device": previous.get("owner_device"), "event_seq": event["event_seq"]})
                elif event.get("type") in {"inbox.new", "inbox.update"}:
                    current = self.store.get_inbox((event.get("item") or {}).get("id"))
                    if current is None:
                        event = {"type": "sync.hint", "reason": "inbox", "event_seq": event["event_seq"]}
                    else:
                        event = {**event, "item": current}
                shaped.append(self._shape(device, event, latest if "pending" in event else None))
            bounded = []
            size = 0
            for event in shaped:
                encoded_size = len(json.dumps(event, ensure_ascii=False).encode("utf8"))
                if encoded_size > MAX_PAYLOAD:
                    event = {"type": "sync.hint", "reason": "oversize", "event_seq": event["event_seq"],
                             "chat_id": event.get("chat_id")}
                    encoded_size = len(json.dumps(event).encode("utf8"))
                if size + encoded_size > 512 * 1024:
                    reply["has_more"] = True
                    reply["cursor"] = bounded[-1]["event_seq"]
                    break
                bounded.append(event)
                size += encoded_size
            reply["events"] = bounded
        await ws.send_json({"type": "resume", "scope": self._replay_scope(device), **reply})

    def sync_snapshot(self, device: Dict[str, Any]) -> Dict[str, Any]:
        """What this device may see right now, with the watermark it is authoritative as of.

        Read the head first, then the state: an event committed in between is after the watermark
        and reaches the phone live (or in a later resume), so applying the snapshot and then those
        events cannot skip one.
        """
        watermark = self.events.head(_BOT.get())
        chats = self.visible_chats(device)
        by_id = {c["id"]: c for c in chats}
        pending = self.store.pending_items()
        seen = {i["id"] for i in pending}
        items = pending + [i for i in self.store.list_inbox() if i["id"] not in seen]
        items = [i for i in items if self.can_see(device, by_id.get(i["chat_id"]))]
        # Deletions repaired for chats this phone can see: a message removed while it was offline.
        deletions: Dict[str, List[str]] = {}
        for chat in chats:
            ids = self.store.deleted_message_ids(chat["id"])
            if ids:
                deletions[chat["id"]] = ids
        return {"server_id": self.server_id(), "bot": _BOT.get(), "scope": self._replay_scope(device), "epoch": self.events.epoch(),
                "watermark": watermark, "chats": chats, "inbox": items, "pending": self.pending_for(device),
                "paused": self.paused_for(device), "me": self.me(device), "deletions": deletions,
                "projects": self.projects.snapshot(device, _BOT.get()),
                "retention": self.events.retention()}

    async def h_sync_snapshot(self, request: web.Request) -> web.Response:
        """The authoritative scoped state a phone applies after a replay it can't trust."""
        device = self._require(request)
        return _json(self.sync_snapshot(device))

    def live_clients(self) -> int:
        """Sockets whose app is in the foreground (a backgrounded PWA may keep its socket briefly)."""
        return sum(1 for ws, meta in self._sockets.items() if not ws.closed and meta.get("visible", True))

    def _event_visible(self, device: Dict[str, Any], event: Dict[str, Any],
                       chats: Optional[Dict[str, Optional[Dict[str, Any]]]] = None) -> bool:
        """Members only hear about their own chats; owners hear everything."""
        if device.get("role") == "owner":
            return True
        if event.get("type") == "bot.activity":
            return False
        if event.get("type") == "system.paused":
            return True
        if str(event.get("type") or "").startswith(("system.", "checkpoint.", "routine.")):
            return False
        if event.get("type") == "chat.delete":
            return event.get("owner_device") == device["id"]
        chat_id = event.get("chat_id")
        if chat_id is None:
            for key in ("chat", "item", "message"):
                value = event.get(key)
                if isinstance(value, dict):
                    chat_id = value.get("id") if key == "chat" else value.get("chat_id")
                    break
        if chat_id is None:
            return event.get("type") in {"pet.update", "system.bots"}
        if chats is None:
            return self.can_see(device, self.store.get_chat(chat_id))
        if chat_id not in chats:
            chats[chat_id] = self.store.get_chat(chat_id)
        return self.can_see(device, chats[chat_id])

    def _event_bot(self, event: Dict[str, Any], chats: Optional[Dict[str, Optional[Dict[str, Any]]]] = None):
        """The bot an event is about (None: the main bot), or _ANY_BOT for server-wide events."""
        if "bot" in event:
            return event["bot"] or None
        chat = event.get("chat") if isinstance(event.get("chat"), dict) else None
        if chat is not None:
            return chat.get("bot") or None
        chat_id = event.get("chat_id")
        for key in ("item", "message"):
            if chat_id is None and isinstance(event.get(key), dict):
                chat_id = event[key].get("chat_id")
        if chat_id is None:
            return _ANY_BOT
        if chats is None:
            chats = {}
        if chat_id not in chats:
            chats[chat_id] = self.store.get_chat(chat_id)
        row = chats[chat_id]
        return (row.get("bot") or None) if row else _ANY_BOT

    def _next_delivery_ticket(self) -> int:
        """Reserve the next delivery turn while the caller still holds ``_publish_lock``."""
        ticket = self._delivery_seq
        self._delivery_seq += 1
        return ticket

    def _finish_delivery(self, ticket: int) -> None:
        """Retire a ticket and wake the next live one. Never awaits, so cancellation cannot skip it.

        A ticket that is cancelled while still queued is only marked done; when the turn reaches it,
        it is stepped over. Earlier tickets are never overtaken.
        """
        self._delivery_done.add(ticket)
        while self._delivery_turn in self._delivery_done:
            self._delivery_done.discard(self._delivery_turn)
            self._delivery_turn += 1
        waiter = self._delivery_waiters.get(self._delivery_turn)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    async def _deliver_in_order(self, ticket: int, items: List[tuple]) -> None:
        """Deliver these events only after every earlier ticket has finished.

        Order is explicit, not a side effect of lock acquisition. Waiting for the turn is inside the
        same ``try`` that retires the ticket: a handler cancelled while queued (aiohttp cancels it when
        its client disconnects) or one whose broadcast fails still hands its turn on, so it cannot
        wedge the stream. Delivery runs outside ``_publish_lock``, so socket I/O cannot block writes.
        """
        try:
            if ticket != self._delivery_turn:
                waiter = asyncio.get_running_loop().create_future()
                self._delivery_waiters[ticket] = waiter
                try:
                    await waiter
                finally:
                    if self._delivery_waiters.get(ticket) is waiter:
                        del self._delivery_waiters[ticket]
            for event, scope, prepared in items:
                if prepared is None and scope is None:
                    await self._broadcast(event)
                elif prepared is None:
                    await self._broadcast(event, scope=scope)
                else:
                    await self._broadcast(event, scope=scope, prepared_chats=prepared)
        finally:
            self._finish_delivery(ticket)

    async def publish(self, write: Callable[[], Any], event_of: Callable[[Any], Any]) -> Any:
        """Commit a change, journal its event or events and send them, in that order and in stream order.

        ``write`` performs the store change and returns what the caller needs; returning ``None``
        means nothing actually changed (a rename that matched no chat, a delete that found no row), so
        nothing is journaled or sent. ``event_of`` builds the wire event from that result, or a list
        of them when one change is two events (a message also updates its chat row). The store change
        and its journal rows share one transaction, so a crash cannot leave a committed change with no
        replay event. The lock only covers the commit and journal; sockets are sent to after it is
        released; explicit delivery tickets keep stream order without letting a stalled phone hold
        up unrelated writes.
        """
        async with self._publish_lock:
            with self.events.transaction():
                result = write()
                events: List[Dict[str, Any]] = []
                if result is not None:
                    built = event_of(result)
                    for payload in built if isinstance(built, list) else [built]:
                        bot = self._event_bot(payload)
                        scopes = [bot] if bot is not _ANY_BOT else list({None, *[b["name"] for b in self.bots()]})
                        for scope in scopes:
                            seq = self.events.append(scope, payload)
                            events.append(({**payload, "event_seq": seq} if seq is not None else payload, scope))
            ticket = self._next_delivery_ticket()
        await self._deliver_in_order(ticket, [(event, scope, None) for event, scope in events])
        return result

    async def broadcast(self, event: Dict[str, Any]) -> None:
        """Journal additive feature events without changing their namespaced payloads.

        These already-committed external feature mutations are at-least-once notifications;
        only publish(write, event_of) provides an atomic mutation + journal transaction.
        """
        async with self._publish_lock:
            chats: Dict[str, Optional[Dict[str, Any]]] = {}
            bot = self._event_bot(event, chats)
            scopes = [bot] if bot is not _ANY_BOT else list({None, *[b["name"] for b in self.bots()]})
            prepared = []
            for scope in scopes:
                seq = self.events.append(scope, event)
                payload = {**event, "event_seq": seq} if seq is not None else event
                prepared.append((payload, scope if seq is not None else _ANY_BOT))
                if seq is None:
                    break
            ticket = self._next_delivery_ticket()
        await self._deliver_in_order(ticket, [(payload, scope, chats) for payload, scope in prepared])

    async def _broadcast(self, event: Dict[str, Any], scope=_ANY_BOT,
                         prepared_chats: Optional[Dict[str, Optional[Dict[str, Any]]]] = None) -> None:
        """Send ``event`` to every socket that may see it. What's the same for every socket (the event's bot
        and chat, its JSON, a pending count) is worked out once, not per socket: this runs on each streamed edit."""
        # Private phone RPCs are sent only by PhoneTools to the selected authenticated socket.
        if str(event.get("type") or "").startswith(("phone_tool.", "phone_tools.")):
            return
        dead: List[Any] = []
        chats = prepared_chats if prepared_chats is not None else {}
        # Snapshot under the lock that registration uses, then let go before any socket I/O.
        async with self._publish_lock:
            sockets = list(self._sockets.items())
        event_bot = self._event_bot(event, chats) if sockets else _ANY_BOT
        pending: Dict[tuple, int] = {}
        encoded: Dict[int, str] = {}
        deliveries: List[Any] = []
        for ws, meta in sockets:
            device = self.store.device_for_token(meta["auth_token"]) if meta.get("auth_token") else self.store.get_device(meta["device"]["id"])
            if device is None:
                dead.append((ws, 1012, b"token replaced, reconnect") if meta.get("replaced") else (ws, 4401, b"unpaired"))
                continue
            if scope is not _ANY_BOT and scope != meta.get("bot"):
                continue
            if not self._event_visible(device, event, chats):
                continue
            if event_bot is not _ANY_BOT and event_bot != meta.get("bot"):
                continue
            out = event
            count = None
            if "pending" in event:
                key = (meta.get("bot"), None if device.get("role") == "owner" else device["id"])
                if key not in pending:
                    with self._bot_context(meta.get("bot")):
                        pending[key] = self.pending_for(device)
                count = pending[key]
            out = self._shape(device, event, count)
            text = encoded.get(id(out)) if out is event else None
            if text is None:
                text = json.dumps(out)
                if out is event:
                    encoded[id(out)] = text
            deliveries.append((ws, text, meta))

        async def deliver(ws: Any, text: str, meta: Dict[str, Any]) -> Any:
            try:
                lock = meta.get("send_lock")
                if lock is None:
                    # A test socket or a legacy registration has no handshake state.
                    await asyncio.wait_for(ws.send_str(text), timeout=SOCKET_SEND_TIMEOUT)
                    return None
                async with lock:
                    ready = meta.get("hello_ready")
                    if ready is not None and not ready.is_set():
                        # Do not wait on a handshake here: queue under the socket's own lock and let
                        # the hello path flush it. A handshaking phone must not delay other sockets.
                        meta.setdefault("hello_queue", []).append(text)
                        return None
                    await asyncio.wait_for(ws.send_str(text), timeout=SOCKET_SEND_TIMEOUT)
                return None
            except Exception:
                return (ws, 1013, b"resync required")

        # One slow socket has its own timeout; it never sits in front of the others.
        results = await asyncio.gather(*(deliver(ws, text, meta) for ws, text, meta in deliveries),
                                       return_exceptions=True)
        dead.extend(item for item in results if isinstance(item, tuple))

        async def close(item: Any) -> None:
            ws, code, message = item
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(code=code, message=message), timeout=0.2)

        # Closing a broken socket is cleanup, not delivery: do every close at once and drop the
        # socket from the registry before waiting on the transport.
        async with self._publish_lock:
            for ws, _code, _message in dead:
                self._sockets.pop(ws, None)
        await asyncio.gather(*(close(item) for item in dead), return_exceptions=True)

    async def broadcast_projects(self, bot: Optional[str]) -> None:
        """Send this bot's project snapshot to each socket, tailored to what that device may see.

        Project events carry private member projects and chat counts, so unlike a plain broadcast the
        payload differs per device. Sockets on other bots never hear it.
        """
        dead = []
        for ws, meta in list(self._sockets.items()):
            if meta.get("bot") != bot:
                continue
            device = self.store.device_for_token(meta["auth_token"]) if meta.get("auth_token") else self.store.get_device(meta["device"]["id"])
            if device is None:
                dead.append(ws)
                continue
            try:
                await asyncio.wait_for(ws.send_json({"type": "project.sync", "bot": bot,
                                    "projects": self.projects.snapshot(device, bot)}), timeout=2.0)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._sockets.pop(ws, None)

    # -- opt-in phone reads ---------------------------------------------------------------

    async def h_phone_tools(self, request):
        if self.phone_tools is None:
            return _error(404, "Phone tools are unavailable on this server")
        from .phone_tools import CATALOG
        device = self._require(request)
        return _json({"catalog": CATALOG, "grants": self.phone_tools.grants(device["id"]),
                      "history": self.phone_tools.history(device["id"], _BOT.get() or ""),
                      "bot_scope": _BOT.get() or "", "server_scope_allowed": device["role"] == "owner"})

    async def h_phone_tools_put(self, request):
        if self.phone_tools is None:
            return _error(404, "Phone tools are unavailable on this server")
        try:
            await self.phone_tools.update(self._require(request), _BOT.get() or "", await self._body(request))
        except ValueError as exc:
            return _error(400, str(exc))
        except PermissionError as exc:
            return _error(403, str(exc))
        return await self.h_phone_tools(request)

    async def h_phone_tools_revoke(self, request):
        if self.phone_tools is None:
            return _error(404, "Phone tools are unavailable on this server")
        await self.phone_tools.revoke(self._require(request)["id"])
        return await self.h_phone_tools(request)

    async def h_phone_tools_log(self, request):
        if self.phone_tools is None:
            return _error(404, "Phone tools are unavailable on this server")
        return _json({"history": self.phone_tools.history(self._require(request)["id"], _BOT.get() or "")})

    # -- devices, verification, audit ---------------------------------------------------------

    async def _close_device_sockets(self, device_id: str, code: int, reason: bytes) -> None:
        self._alive_cache.pop(device_id, None)
        if self.phone_tools is not None:
            await self.phone_tools.revoke(device_id)
        for ws, meta in list(self._sockets.items()):
            if meta["device"]["id"] == device_id:
                with contextlib.suppress(Exception):
                    await ws.close(code=code, message=reason)

    async def h_devices(self, request: web.Request) -> web.Response:
        me = self._require(request)
        return _json({"devices": [{**d, "current": d["id"] == me["id"]} for d in self.store.list_devices()]})

    async def h_device_update(self, request: web.Request) -> web.Response:
        me = self._require(request)
        device_id = request.match_info["device_id"]
        body = await self._body(request)
        role = body.get("role")
        if role is not None and role not in ROLES:
            return _error(400, "role must be owner or member")
        before = self.store.get_device(device_id)
        if before is None:
            return _error(404, "no such device")
        try:
            after = self.store.update_device(device_id, name=str(body["name"]) if "name" in body else None, role=role)
        except ValueError as exc:
            return _error(400, str(exc))
        if after["name"] != before["name"]:
            self.audit("device.renamed", me, f"{before['name']} → {after['name']}")
        if after["role"] != before["role"]:
            self.audit("device.role", me, f"{after['name']}: {before['role']} → {after['role']}")
            if after["role"] == "member":
                self.home_chat(after)
            # Its view of chats and the inbox changes: make it reconnect and load them again.
            await self._close_device_sockets(device_id, 4000, b"role changed")
        return _json({"device": after})

    async def h_device_delete(self, request: web.Request) -> web.Response:
        me = self._require(request)
        device = self.store.get_device(request.match_info["device_id"])
        if device is None:
            return _error(404, "no such device")
        try:
            self.store.remove_device(device["id"], keep_an_owner=True)
        except ValueError as exc:
            return _error(400, str(exc))
        self.audit("device.removed", me, f"{device['name']} ({device['role']})")
        await self._close_device_sockets(device["id"], 4401, b"unpaired")
        return _json({"ok": True})

    async def h_pairing_code(self, request: web.Request) -> web.Response:
        """A single-use code for another phone, shown as a QR on this one."""
        me = self._require(request)
        body = await self._body(request)
        role = str(body.get("role") or "member")
        if role not in ROLES:
            return _error(400, "role must be owner or member")
        code = self.store.create_pair_code(role=role)
        self.audit("pairing_code", me, f"for a new {role}")
        return _json({"code": code, "role": role, "fingerprint": self.keys.fingerprint,
                      "expires_at": time.time() + 600})

    async def h_device_verify(self, request: web.Request) -> web.Response:
        """A phone paired before verified pairing (or by typing a code) proves it scanned a fresh code
        from this server, and registers the key it signs owner actions with."""
        device = self._require(request)
        # Redeems the same codes as /api/pair, so wrong guesses count against the same limit.
        throttle = "device:" + device["id"]
        if self._pair_throttled(throttle):
            return _error(429, "Too many attempts. Wait a minute and try again.")
        body = await self._body(request)
        try:
            data = self.keys.unseal_json(str(body.get("sealed") or ""), "verify", device["id"])
        except (keys.SealError, ValueError):
            self._pair_failed(throttle)
            return _error(400, "This verification couldn't be opened. Scan a new code and try again.")
        sign_key = str(data.get("sign_key") or "")
        if data.get("pinned") is not True or not keys.valid_public_key(sign_key):
            return _error(400, "Verify by scanning a code, so this phone can check the server's key.")
        if self.store.device_sign_key(device["id"]):
            problem = await self._signature_problem(request, device)
            if problem:
                needs = {"needs": "verify"} if problem in (VERIFY_FIRST, BAD_SIGNATURE) else {}
                return _json({"error": problem, **needs}, status=403)
        if self.store.redeem_pair_code(str(data.get("code") or ""), target_role=device["role"]) is None:
            self._pair_failed(throttle)
            return _error(403, "This code is invalid or expired. Make a new one and try again.")
        self._pair_failures.pop(throttle, None)
        device = self.store.set_device_key(device["id"], sign_key)
        self.audit("device.verified", device, device["name"])
        return _json({"device": device, "me": self.me(device)})

    async def h_rotate_token(self, request: web.Request) -> web.Response:
        device = self._require(request)
        token = self.store.rotate_token(device["id"])
        if token is None:
            return _error(404, "no such device")
        self.audit("token.rotated", device, device["name"])
        # Sockets opened with the old token would otherwise be closed as "unpaired" by the next broadcast, which
        # the app reads as signed out. They get an ordinary "reconnect" code instead, and only after the response
        # has gone out: the app retries as soon as a socket closes and must already hold the new token, or it
        # would present the old one. They are not moved to the new token: the old one "no longer works".
        old = [ws for ws, meta in self._sockets.items() if meta["device"]["id"] == device["id"]]
        for ws in old:
            self._sockets[ws]["replaced"] = True  # a broadcast in the meantime must not call it "unpaired" either
        if old:
            self._spawn(self._close_replaced_sockets(old))
        return _json({"token": token})

    async def _close_replaced_sockets(self, sockets: List[Any]) -> None:
        await asyncio.sleep(ROTATE_CLOSE_DELAY_SECONDS)  # let the response reach the phone first
        for ws in sockets:
            with contextlib.suppress(Exception):
                await ws.close(code=1012, message=b"token replaced, reconnect")

    async def h_audit(self, request: web.Request) -> web.Response:
        self._require(request)
        try:
            before = int(request.query["before"]) if request.query.get("before") else None
            limit = int(request.query.get("limit") or 100)
        except ValueError:
            return _error(400, "before and limit must be numbers")
        return _json({"entries": self.store.list_audit(before=before, limit=limit)})

    # -- pickers (/model, /reasoning, /fast, command confirmations) ------------------------------

    async def post_picker(self, chat_id: str, kind: str, title: str, data: Dict[str, Any],
                          callback: Callable[..., Awaitable[Any]], ttl: float = PICKER_SECONDS) -> Optional[Dict[str, Any]]:
        """A card in the chat the owner taps to answer. ``callback`` gets the choice and returns the
        reply, which replaces the card's question."""
        picker_id = new_id()
        meta = {"picker": {"id": picker_id, "kind": kind, **data, "status": "open", "expires_at": time.time() + ttl}}
        message = await self.post_message(chat_id, title, role="bot", meta=meta, push=False)
        if message is None:
            return None
        self._pickers[picker_id] = {"callback": callback, "chat_id": chat_id, "message_id": message["id"],
                                    "kind": kind, "expires": time.monotonic() + ttl}
        return message

    async def _close_picker(self, message_id: str, text: Optional[str], **change: Any) -> Optional[Dict[str, Any]]:
        message = self.store.get_message(message_id)
        if message is None or "picker" not in (message.get("meta") or {}):
            return None
        meta = dict(message["meta"])
        meta["picker"] = {**meta["picker"], **change}
        return await self.publish(
            lambda: self.store.update_message(message_id, text if text is not None else message["text"], meta=meta),
            lambda row: {"type": "message.update", "chat_id": row["chat_id"], "message": row})

    async def h_picker_select(self, request: web.Request) -> web.Response:
        device = self._require(request)
        picker_id = request.match_info["picker_id"]
        body = await self._body(request)
        entry = self._pickers.get(picker_id)
        if entry is None or time.monotonic() > entry["expires"]:
            self._pickers.pop(picker_id, None)
            message_id = str(body.get("message_id") or (entry or {}).get("message_id") or "")
            message = self.store.get_message(message_id) if message_id else None
            if message and (message.get("meta") or {}).get("picker", {}).get("id") == picker_id \
                    and self.can_see(device, self.store.get_chat(message["chat_id"])):
                await self._close_picker(message_id, None, status="expired")
            return _error(410, "This choice has expired. Run the command again for a new one.")
        message = self.store.get_message(entry["message_id"])
        if message is None or not self.can_see(device, self.store.get_chat(entry["chat_id"])):
            return _error(404, "no such picker")
        if entry.get("busy"):
            return _error(409, "This choice is being applied. Wait a moment.")
        picker = message["meta"]["picker"]
        kind = entry["kind"]
        if kind == "model":
            provider, model = str(body.get("provider") or "").strip(), str(body.get("model") or "").strip()
            allowed = {(p.get("slug"), m) for p in picker.get("providers") or [] for m in p.get("models") or []}
            custom = any(p.get("slug") == provider and p.get("custom_models") for p in picker.get("providers") or [])
            if (provider, model) not in allowed and not (custom and model and len(model) <= 512 and not any(c.isspace() or ord(c) < 32 for c in model)):
                return _error(400, "pick one of the models offered")
            args, label = (entry["chat_id"], model, provider), model
        else:
            value = str(body.get("value") or "")
            choices = {str(c.get("value")): str(c.get("label") or c.get("value")) for c in picker.get("choices") or []}
            if value not in choices:
                return _error(400, "pick one of the options offered")
            args, label = ((entry["chat_id"], value) if kind == "choice" else (value,)), choices[value]
        entry["busy"] = True  # retain it while applying, so another device cannot expire this card
        previous = self.chat_model(entry["chat_id"]) if kind == "model" and self.chat_model is not None else None
        try:
            reply = await entry["callback"](*args)
        except Exception as exc:
            logger.warning("[winglet] picker callback failed", exc_info=True)
            # Leave the card answerable after a failure, without racing a second tap
            # while the callback is running. Do not show a successful selection.
            entry["busy"] = False
            refused = self.hermes is not None and isinstance(exc, self.hermes.HermesRefused)
            return _error(400 if refused else 502, str(exc) if refused else "That didn't work. Try again.")
        # Hermes callbacks return user-facing error text as well as confirmations.
        if kind == "model" and self.chat_model is not None:
            actual = self.chat_model(entry["chat_id"])
            actual_model = str((actual or {}).get("model") or "")
            actual_provider = str((actual or {}).get("provider") or "")
            same_model = actual_model == model or (actual_model.split("/")[-1] == model.split("/")[-1]
                                                    and ("/" not in actual_model or "/" not in model))
            same_provider = not actual_provider or actual_provider == provider or (actual_provider == "custom" and provider.startswith("custom:"))
            if not actual_model or (actual == previous and not (same_model and same_provider)):
                entry["busy"] = False
                return _error(400, str(reply or "The model was not changed. Try again."))
        self._pickers.pop(picker_id, None)  # one successful answer per card
        updated = await self._close_picker(entry["message_id"], str(reply or message["text"]), status="done",
                                           selected=label, by=device["name"])
        self.audit("picker", device, f"{kind}: {label}")
        return _json({"message": updated})

    # -- your agent: model, providers, persona, memory, usage ------------------------------------

    def _need_hermes(self):
        if self.hermes is None:
            raise web.HTTPNotFound(text=json.dumps({"error": "This server can't do that yet."}), content_type="application/json")
        return self.hermes

    async def _call(self, fn, *args, **kwargs):
        """Run a Hermes function off the event loop; its refusals become 400s with Hermes's message."""
        h = self._need_hermes()
        try:
            if asyncio.iscoroutinefunction(fn):
                return await fn(*args, **kwargs)
            return await asyncio.to_thread(fn, *args, **kwargs)
        except h.HermesRefused as exc:
            raise web.HTTPBadRequest(text=json.dumps({"error": str(exc)}), content_type="application/json")
        except h.HermesUnavailable:
            raise web.HTTPNotFound(text=json.dumps({"error": "This Hermes version can't do that."}), content_type="application/json")


    def _config_authorized(self, request):
        from .advanced_config import ConfigRefused
        device = self._device(request)
        if not device or device.get("role") != "owner" or not device.get("verified"):
            raise ConfigRefused("Only a currently verified owner can manage configuration.", status=403)
        bot = self.bot_name()
        if bot and not any(row["name"] == bot for row in self.bots_state(fresh=True)["bots"]):
            raise ConfigRefused("This bot is no longer available.", status=404)
        return device

    async def _config_request(self, request, *, preview=False, apply=False):
        from .advanced_config import ConfigRefused
        try:
            device = self._config_authorized(request)
            body = await self._body(request) if preview or apply else None
            result = await self._call(self._need_hermes().advanced_config,
                                      body, apply=apply, authorize=lambda: self._config_authorized(request))
            self._config_authorized(request)
            if apply:
                self.audit("config.apply", device, "Changed settings: " + ", ".join(result["changed"]))
            return _json(result)
        except ConfigRefused as exc:
            return _json({"error": str(exc), "fields": exc.fields}, status=exc.status)

    async def h_config_catalog(self, request):
        return await self._config_request(request)

    async def h_config_preview(self, request):
        return await self._config_request(request, preview=True)

    async def h_config_apply(self, request):
        return await self._config_request(request, apply=True)

    async def h_agent(self, request: web.Request) -> web.Response:
        """The configured model, and the one a chat is really using when Hermes knows it."""
        device = self._require(request)
        h = self._need_hermes()
        configured = await self._call(h.configured_model)
        chat_id = request.query.get("chat") or ""
        chat = None
        if chat_id and self.chat_model is not None and self.can_see(device, self.store.get_chat(chat_id)):
            chat = self.chat_model(chat_id)
        return _json({"configured": configured, "chat": chat})

    async def h_models(self, request: web.Request) -> web.Response:
        self._require(request)
        data = await self._call(self._need_hermes().model_options)
        data["providers"] = [p for p in data["providers"] if p["authenticated"]]
        return _json(data)

    async def h_model_default(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        provider, model = str(body.get("provider") or "").strip(), str(body.get("model") or "").strip()
        if not provider or not model:
            return _error(400, "provider and model are required")
        result = await self._call(self._need_hermes().set_default_model, provider, model, confirm=bool(body.get("confirm")))
        if result.get("ok"):
            self.audit("model.default", device, f"{result['provider']} · {result['model']}")
        return _json(result)

    async def h_providers(self, request: web.Request) -> web.Response:
        self._require(request)
        data = await self._call(self._need_hermes().model_options, include_unconfigured=True)
        providers = [{k: p[k] for k in ("slug", "name", "authenticated", "is_current", "auth_type", "key_env", "total_models", "warning")}
                     for p in data["providers"]]
        return _json({"providers": providers, "current": {"model": data["model"], "provider": data["provider"]}})

    async def h_provider_key(self, request: web.Request) -> web.Response:
        """Save a provider's API key. It arrives sealed to the server key and is never sent back."""
        device = self._require(request)
        h = self._need_hermes()
        refused = self._secrets_refused(device)
        if refused is not None:
            return refused
        body = await self._body(request)
        try:
            data = self.keys.unseal_json(str(body.get("sealed") or ""), "provider-key", device["id"])
        except (keys.SealError, ValueError):
            return _error(400, "The key couldn't be opened. Make sure the app is up to date and try again.")
        env, value = str(data.get("env") or ""), str(data.get("value") or "").strip()
        known = {p["key_env"] for p in (await self._call(h.model_options, include_unconfigured=True))["providers"] if p.get("key_env")}
        if env not in known or not _KEY_ENV.match(env):
            return _error(400, "That isn't a provider key this server knows.")
        if not value or len(value) > 4096 or any(c.isspace() for c in value):
            return _error(400, "That doesn't look like an API key.")
        check = await h.check_provider_key(env, value)
        if not check["ok"] and check["reachable"]:
            self.audit("provider.key", device, f"{env} rejected by the provider", outcome="refused")
            return _error(400, check["message"])
        await self._call(h.save_provider_key, env, value)
        self.audit("provider.key", device, f"{env} set (ends {value[-4:]})")
        return _json({"ok": True, "note": check.get("message", "")})

    async def h_provider_key_delete(self, request: web.Request) -> web.Response:
        device = self._require(request)
        env = request.match_info["env"]
        if not _KEY_ENV.match(env):
            return _error(400, "That isn't a provider key.")
        found = await self._call(self._need_hermes().remove_provider_key, env)
        if not found:
            return _error(404, "That key isn't set.")
        self.audit("provider.key", device, f"{env} removed")
        return _json({"ok": True})

    async def h_identity(self, request: web.Request) -> web.Response:
        self._require(request)
        persona = await self._call(self._need_hermes().read_persona)
        return _json({**persona, "bot": self.bot()})

    async def h_identity_put(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        content = body.get("content")
        if not isinstance(content, str) or len(content) > MAX_PERSONA:
            return _error(400, f"The persona must be text, at most {MAX_PERSONA:,} characters.")
        await self._call(self._need_hermes().write_persona, content)
        self.audit("persona", device, f"edited ({len(content):,} characters); applies to new chats")
        return _json({"ok": True})

    async def h_memory(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json(await self._call(self._need_hermes().memory))

    async def h_memory_edit(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        action, target = str(body.get("action") or ""), str(body.get("target") or "")
        data = await self._call(self._need_hermes().edit_memory, action, target,
                                str(body.get("entry") or ""), str(body.get("content") or ""))
        what = "about you" if target == "user" else "in its notes"
        self.audit("memory", device, {"add": "added", "replace": "edited", "remove": "removed"}.get(action, action)
                   + f" an entry {what}")
        return _json(data)

    async def h_usage(self, request: web.Request) -> web.Response:
        self._require(request)
        try:
            days = int(request.query.get("days") or 30)
        except ValueError:
            return _error(400, "days must be a number")
        data = await self._call(self._need_hermes().usage, days)
        rate = getattr(self.rates, "rate", None)
        if rate and isinstance(data, dict):
            data = {**data, "usd_gbp": rate}  # additive: absent until a rate has been fetched
        return _json(data)

    async def h_usage_hours(self, request: web.Request) -> web.Response:
        """Tokens and cost per hour for the last ``days`` (default 7, at most 40); see ``hermes_api.usage_hours``."""
        self._require(request)
        try:
            days = int(request.query.get("days") or 7)
        except ValueError:
            return _error(400, "days must be a number")
        days = max(1, min(days, 40))
        return _json(await self._call(self._need_hermes().usage_hours, days))

    # -- bots: other Hermes profiles on this server ----------------------------------------------

    async def h_bots(self, request: web.Request) -> web.Response:
        """The bots on this server, and whether the gateway serves them all (Hermes's multi-profile mode)."""
        self._require(request)
        state = await asyncio.to_thread(self.bots_state, True)
        if self.activity_provider is None:
            return _json(state)
        activity = await self.refresh_bot_activity()
        return _json({**state, "bot_activity": activity,
                      "bots": [{**bot, "activity": activity.get(bot["name"])} for bot in state["bots"]]})

    async def h_bot_create(self, request: web.Request) -> web.Response:
        """Make a new bot the way Hermes Desktop does, as a job (Hermes seeds its skills and tells the gateway)."""
        device = self._require(request)
        h = self._need_hermes()
        if _BOT.get():
            return _error(400, "Make new bots from the main bot.")
        body = await self._body(request)
        name = str(body.get("name") or "").strip().lower()
        title = str(body.get("title") or "").strip()[:60]
        persona = str(body.get("persona") or "").strip()
        if not _BOT_NAME.fullmatch(name) or name == "default":
            return _error(400, "Give it a short name: lowercase letters, numbers and dashes.")
        if not title:
            return _error(400, "Give it a name to show.")
        if len(persona) > MAX_PERSONA:
            return _error(400, f"The persona must be at most {MAX_PERSONA:,} characters.")
        if any(b["name"] == name for b in self.bots_state(fresh=True)["bots"]):
            return _error(409, f"There's already a bot called {name}.")
        job = await self._begin_job(request, device, "bot_create", {"bot": name, "message": f"Making {title}…"}, body=body)
        if isinstance(job, web.Response):
            return job
        self.audit("bot.create", device, f"made {title} ({name})")
        self._spawn(self._create_bot(job["id"], name, title, persona, str(body.get("description") or "").strip()[:300]))
        return _json({"job": job}, status=202)

    def _bot_param(self, request: web.Request) -> str:
        name = request.match_info["name"]
        if not _BOT_NAME.fullmatch(name) or name == "default" or not any(b["name"] == name for b in self.bots_state(fresh=True)["bots"]):
            raise web.HTTPNotFound(text=json.dumps({"error": "That bot isn't on this server any more."}),
                                   content_type="application/json")
        return name

    async def _bots_changed(self) -> None:
        # The bot change itself has already happened; a failed refresh must be seen in the log, not die as an
        # unretrieved task exception, and must not turn a finished rename or delete into an error.
        try:
            state = await asyncio.to_thread(self.bots_state, True)
            await self.broadcast({"type": "system.bots", "bot": None, "bots": state["bots"]})
        except Exception:
            logger.warning("[winglet] couldn't tell the phones the bot list changed", exc_info=True)

    def bots_changed_soon(self) -> asyncio.Task:
        """Refresh every phone's bot list in the background (from the loop), keeping a reference to the task."""
        return self._spawn(self._bots_changed())

    async def h_bot_rename(self, request: web.Request) -> web.Response:
        device = self._require(request)
        name = self._bot_param(request)
        title = str((await self._body(request)).get("title") or "").strip()[:60]
        if not title:
            return _error(400, "Give it a name to show.")
        with self._bot_context(None):
            bot = await self._call(self._need_hermes().rename_bot, name, title)
        self.audit("bot.rename", device, f"{name} is now called {title}")
        await self._bots_changed()
        return _json({"bot": bot})

    async def h_bot_delete(self, request: web.Request) -> web.Response:
        """Delete a bot: its Hermes profile (memory, skills, sessions) and its chats here."""
        device = self._require(request)
        name = self._bot_param(request)
        with self._bot_context(None):
            await self._call(self._need_hermes().delete_bot, name)
        for chat in self.store.list_chats(bot=name):
            for row in self.store.chat_uploads(chat["id"]):
                self._remove_upload(row)
            self.store.delete_chat(chat["id"])
        self.audit("bot.delete", device, f"deleted {name}")
        await self._bots_changed()
        return _json({"ok": True})

    async def _create_bot(self, job_id: str, name: str, title: str, persona: str, description: str) -> None:
        h = self._need_hermes()
        try:
            await asyncio.to_thread(h.create_bot, name, title, persona, description)
        except h.HermesRefused as exc:
            await self._finish_job(job_id, "failed", _clip(str(exc), 300))
            return
        except Exception:
            logger.warning("[winglet] bot creation failed", exc_info=True)
            await self._finish_job(job_id, "failed", "The bot couldn't be made. The server log has the details.")
            return
        # Hermes notices the new profile and starts its adapter within a few seconds; give it that long before
        # saying it hasn't started (a restart is only the fallback).
        deadline = time.monotonic() + self.bot_start_wait
        while True:
            state = await asyncio.to_thread(self.bots_state, True)
            served = any(b["name"] == name and b.get("served") for b in state["bots"])
            if served or time.monotonic() >= deadline:
                break
            await asyncio.sleep(2)
        # Phones learn about the bot before they hear it's ready, so they can open it straight away.
        await self.broadcast({"type": "system.bots", "bot": None, "bots": state["bots"]})
        await self._finish_job(job_id, "succeeded", f"{title} is ready." if served else
                               f"{title} is made, but Hermes hasn't started it yet. Give it a minute; if it stays offline, restart the server.", bot=name, needs_restart=not served)

    # -- the agent's pet: its animated face, from Hermes's pet store and petdex.dev ---------------

    def pet_signature(self, slug: str, bot: Optional[str] = None) -> str:
        """Pet images load in image views that can't send the device token, so their links are signed, for the
        bot whose pet it is."""
        key = self.store.secret("media_key").encode()
        return hmac.new(key, (f"pet:{bot}:{slug}" if bot else f"pet:{slug}").encode(), hashlib.sha256).hexdigest()[:32]

    def _pet_link_query(self, slug: str) -> str:
        bot = _BOT.get()
        return f"{f'bot={quote(bot)}&' if bot else ''}sig={self.pet_signature(slug, bot)}"

    def _pet_thumb_url(self, slug: str) -> str:
        return f"/api/pets/{quote(slug)}/thumb?{self._pet_link_query(slug)}"

    def _pet_view(self, sheet: Dict[str, Any]) -> Dict[str, Any]:
        """A pet as the app draws it: its spritesheet is a signed link, never a path on the server."""
        slug = sheet["slug"]
        view = {k: v for k, v in sheet.items() if k != "path"}
        view["sheet_url"] = f"/api/pets/{quote(slug)}/sheet?rev={sheet['revision']}&{self._pet_link_query(slug)}"
        view["thumb_url"] = self._pet_thumb_url(slug)
        return view

    def _pet_slug(self, request: web.Request) -> str:
        slug = request.match_info["slug"]
        if not _PET_SLUG.fullmatch(slug):
            raise web.HTTPNotFound(text=json.dumps({"error": "No such pet."}), content_type="application/json")
        return slug

    def _pet_link_bot(self, request: web.Request, slug: str) -> Optional[str]:
        """The bot a signed pet link is for ("" for the main one), or None when the link isn't good."""
        bot = request.query.get("bot", "")
        if self.hermes is None or (bot and not _BOT_NAME.fullmatch(bot)):
            return None
        if not hmac.compare_digest(request.query.get("sig", ""), self.pet_signature(slug, bot or None)):
            return None
        if bot and not any(b["name"] == bot for b in self.bots()):
            return None  # deleted since the link was made
        return bot

    async def _pet_changed(self) -> None:
        """Every phone redraws the agent's face: members see the same pet as owners."""
        await self.broadcast({"type": "pet.update", "bot": _BOT.get()})

    async def h_pet(self, request: web.Request) -> web.Response:
        """The pet showing for this bot, or none."""
        self._require(request)
        h = self.hermes
        if h is None or not self._has(h, "pets_available"):
            return _json({"pet": None})
        try:
            sheet = await asyncio.to_thread(h.active_pet)
        except Exception:
            logger.debug("[winglet] couldn't read the active pet", exc_info=True)
            sheet = None
        return _json({"pet": self._pet_view(sheet) if sheet else None})

    async def h_pets(self, request: web.Request) -> web.Response:
        self._require(request)
        h = self._need_hermes()
        # The gallery comes next and its first fetch from petdex is slow: start it now.
        with contextlib.suppress(Exception):
            h.prefetch_pet_catalog()
        data = await self._call(h.pets)
        for pet in data["pets"]:
            pet["thumb_url"] = self._pet_thumb_url(pet["slug"])
        return _json(data)

    async def h_pet_catalog(self, request: web.Request) -> web.Response:
        self._require(request)
        try:
            offset = max(0, int(request.query.get("offset") or 0))
        except ValueError:
            return _error(400, "offset must be a number")
        query = request.query.get("q", "").strip()[:100]
        source = request.query.get("source") or "petdex"
        if source not in PET_SOURCES:
            return _error(400, "That pet source isn't offered.")
        h = self._need_hermes()
        call = (h.pet_catalog, query, offset) if source == "petdex" else (h.pet_catalog_from, source, query, offset)
        try:
            # Within the app's request timeout. The fetch carries on and Hermes caches it, so asking
            # again in a moment gets the gallery.
            data = await asyncio.wait_for(self._call(*call), PET_CATALOG_WAIT)
        except asyncio.TimeoutError:
            return _json({"loading": True, "total": 0, "pets": []})
        for pet in data["pets"]:
            pet["thumb_url"] = self._pet_thumb_url(pet["slug"])
        return _json(data)

    async def h_pet_sheet(self, request: web.Request) -> web.StreamResponse:
        slug = self._pet_slug(request)
        bot = self._pet_link_bot(request, slug)
        if bot is None:
            return _error(404, "not found")
        try:
            with self._bot_context(bot or None):
                sheet = await asyncio.to_thread(self.hermes.pet_sheet, slug)
        except Exception:
            sheet = None
        if not sheet:
            return _error(404, "not found")
        # A link names the version of the sheet it was made for, so that version never changes.
        current = request.query.get("rev") == sheet["revision"]
        return web.FileResponse(sheet["path"], headers={
            "Content-Type": sheet["mime"], "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=31536000, immutable" if current else "private, no-cache",
            "Content-Security-Policy": "default-src 'none'; sandbox"})

    async def h_pet_thumb(self, request: web.Request) -> web.Response:
        slug = self._pet_slug(request)
        bot = self._pet_link_bot(request, slug)
        if bot is None:
            return _error(404, "not found")
        async with self._pet_thumbs:
            try:
                with self._bot_context(bot or None):
                    data = await asyncio.to_thread(self.hermes.pet_thumbnail, slug)
            except Exception:
                logger.debug("[winglet] pet thumbnail failed", exc_info=True)
                data = None
        if not data:
            return _error(404, "not found")
        return web.Response(body=data, headers={
            "Content-Type": "image/png", "Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox"})

    async def h_pet_display(self, request: web.Request) -> web.Response:
        device = self._require(request)
        on = self._required_bool(await self._body(request), "enabled")
        pet = await self._call(self._need_hermes().show_pet, on)
        self.audit("pet", device, f"showed {pet['name']}" if pet else "turned the pet off")
        await self._pet_changed()
        return _json({"enabled": on, "pet": pet})

    async def h_pet_adopt(self, request: web.Request) -> web.Response:
        """Make a pet the agent's face. One that isn't installed yet comes from petdex, as a job."""
        device = self._require(request)
        h = self._need_hermes()
        slug = self._pet_slug(request)
        body = await self._body(request)
        source = str(body.get("source") or request.query.get("source") or "petdex")
        if source not in PET_SOURCES:
            return _error(400, "That pet source isn't offered.")
        if source != "petdex" and not self._has_attr(h, "adopt_pet_from"):
            return _error(404, "This Hermes version can't do that.")
        # A retried request answers as the first one did, and never undoes a choice made since.
        key = str(body.get("idempotency_key") or "")[:64]
        if key:
            if (existing := self.store.job_by_key(key)) is not None:
                return _json({"job": existing}, status=202)
            if key in self._pet_choices:
                return _json({"pet": self._pet_choices[key]})
        if await self._call(h.pet_installed, slug):
            pet = await self._call(h.adopt_pet, slug)
            if key:
                self._pet_choices[key] = pet
                while len(self._pet_choices) > PET_CHOICES_KEPT:
                    self._pet_choices.pop(next(iter(self._pet_choices)))
            self.audit("pet", device, f"chose {pet['name']}")
            await self._pet_changed()
            return _json({"pet": pet})
        where = PET_SOURCES[source]
        job = await self._begin_job(request, device, "pet_install", {"pet": slug, "message": f"Getting {slug} from {where}…"},
                                    body=body)
        if isinstance(job, web.Response):
            return job
        self.audit("pet", device, f"adopted {slug} from {where}")
        self._spawn(self._adopt_pet(job["id"], slug, source))
        return _json({"job": job}, status=202)

    async def _adopt_pet(self, job_id: str, slug: str, source: str = "petdex") -> None:
        h = self._need_hermes()
        try:
            pet = await asyncio.to_thread(h.adopt_pet, slug) if source == "petdex" \
                else await asyncio.to_thread(h.adopt_pet_from, source, slug)
        except h.HermesRefused as exc:
            await self._finish_job(job_id, "failed", _clip(str(exc), 300))
            return
        except Exception:
            logger.warning("[winglet] pet install failed", exc_info=True)
            await self._finish_job(job_id, "failed", "The pet couldn't be installed. The server log has the details.")
            return
        await self._finish_job(job_id, "succeeded", f"{pet['name']} is your agent's pet now.", pet=pet["slug"])
        await self._pet_changed()

    async def h_pet_remove(self, request: web.Request) -> web.Response:
        device = self._require(request)
        slug = self._pet_slug(request)
        if not await self._call(self._need_hermes().remove_pet, slug):
            return _error(404, "That pet isn't installed.")
        self.audit("pet", device, f"removed {slug}")
        await self._pet_changed()
        return _json({"ok": True})

    # -- control center: health, pause, restart, updates, logs, schedule --------------------------

    async def h_settings(self, request: web.Request) -> web.Response:
        """The plugin settings the app and CLI can read.  Owner-only to change."""
        self._require(request)
        return _json({"autoUpdate": self_update.auto_update_enabled(self.store)})

    async def h_settings_put(self, request: web.Request) -> web.Response:
        device = self._require(request)
        if device.get("role") != "owner":
            return _error(403, "Only the owner can change server settings.")
        body = await self._body(request)
        if "autoUpdate" not in body or not isinstance(body["autoUpdate"], bool):
            return _error(400, "autoUpdate must be true or false.")
        was_enabled = self_update.auto_update_enabled(self.store)
        enabled = self_update.set_auto_update(self.store, body["autoUpdate"])
        if enabled and not was_enabled:
            try:
                await asyncio.to_thread(self_update.clear_attempts, self.update_home)
            except ValueError as exc:
                return _error(500, f"autoUpdate was set, but the update attempt record could not be cleared: {exc}")
        self.audit("settings.auto_update", device, "on" if enabled else "off")
        return _json({"autoUpdate": enabled})

    async def h_system(self, request: web.Request) -> web.Response:
        """Everything the Server screen shows at once: versions, host health, pause and recent jobs."""
        self._require(request)
        h = self._need_hermes()
        host = await asyncio.to_thread(h.system_stats)
        try:
            paused = await asyncio.to_thread(h.paused)
            can_pause = True
        except h.HermesUnavailable:
            paused, can_pause = None, False
        last = self_update.last_success(self.update_home)
        watchdog = self_update.watchdog_status(self.update_home)
        return _json({"version": VERSION, "hermes_version": self.hermes_version() or "",
                       "uptime_seconds": int(time.time() - self.started_at), "host": host,
                       "paused": paused, "can_pause": can_pause, "connection": self.connection,
                       "autoUpdate": self_update.auto_update_enabled(self.store),
                       "updatedAt": last["updatedAt"] if last else None,
                       "updateWatchdog": watchdog,
                       "devices": len(self.store.list_devices()), "jobs": self.store.list_jobs(limit=5)})

    def paused_for(self, device: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Whether new work is on hold. Members learn that it is, not the owner's note about why."""
        if self.hermes is None:
            return None
        try:
            state = self.hermes.paused()
        except Exception:
            return None
        return state if device.get("role") == "owner" else self._member_pause(state)

    @staticmethod
    def _member_pause(state: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return {"reason": None, "engaged_at": state.get("engaged_at")} if state else None

    @staticmethod
    def _required_bool(body: Dict[str, Any], key: str) -> bool:
        value = body.get(key)
        if not isinstance(value, bool):
            raise web.HTTPBadRequest(
                text=json.dumps({"error": f"{key} must be true or false."}),
                content_type="application/json")
        return value

    async def h_pause(self, request: web.Request) -> web.Response:
        """Hold all new work (Hermes's /pause) or let it continue. Running turns are not cut off."""
        device = self._require(request)
        body = await self._body(request)
        on = self._required_bool(body, "paused")
        reason = _clip(str(body.get("reason") or ""), 200) or f"Paused from {device['name']}"
        state = await self._call(self._need_hermes().set_paused, on, reason)
        self.audit("system.pause", device, f"paused new work: {reason}" if on else "resumed new work")
        body = await self.publish(lambda: {"paused": state}, lambda value: {"type": "system.paused", **value})
        return _json(body)

    def _busy_job(self) -> Optional[Dict[str, Any]]:
        return next((j for j in self.store.list_jobs(running=True) if j["detail"].get("boot") == self.boot_id), None)

    async def h_restart(self, request: web.Request) -> web.Response:
        device = self._require(request)
        h = self._need_hermes()
        job = await self._begin_job(request, device, "restart", {"message": "Restarting…"})
        if isinstance(job, web.Response):
            return job
        self.audit("system.restart", device, "restarted the gateway")
        self._spawn(self._restart_soon(job["id"], h))
        return _json({"job": job}, status=202)

    async def h_update(self, request: web.Request) -> web.Response:
        device = self._require(request)
        h = self._need_hermes()
        body = await self._body(request)
        target = str(body.get("target") or "")
        if target not in ("hermes", "winglet"):
            return _error(400, "target must be hermes or winglet")
        if target == "winglet":
            return await self._start_winglet_update(request, device, h, body)
        detail = {"from": self.hermes_version() or "", "message": "Starting the update…"}
        job = await self._begin_job(request, device, "hermes_update", detail, body=body)
        if isinstance(job, web.Response):
            return job
        self.audit("system.update", device, "started a Hermes update")
        self._spawn(self._run_hermes_update(job["id"], h))
        return _json({"job": job}, status=202)

    async def _fresh_owner(self, request: web.Request, device: Dict[str, Any]) -> Optional[web.Response]:
        """Re-check authority after every awaited step, binding the signature to the key that is still current."""
        sign_key = request.get("verified_sign_key")
        current = self.store.get_device(device["id"])
        if (current is None or current.get("role") != "owner" or not current.get("verified")
                or sign_key is None or sign_key != self.store.device_sign_key(current["id"])):
            self.store.add_audit("refused", device=device, summary="POST /api/system/update: authority changed before the job", outcome="refused")
            return _error(403, "Your device no longer has owner authority. Nothing was changed.")
        return None

    async def _start_winglet_update(self, request: web.Request, device: Dict[str, Any], h: Any, body: Dict[str, Any]) -> web.Response:
        """The phone names a version and nothing else. The server accepts it only if it is exactly the newest published
        release and newer than the one running; the repository and the commit come from its own GitHub lookup."""
        key = str(body.get("idempotency_key") or "")[:64] or None
        if key:
            existing = self.store.job_by_key(key)
            if existing is not None:  # a retry, perhaps after the restart: answer with the job, not with "already up to date"
                return _json({"job": existing}, status=202) if existing["kind"] == "winglet_update" else _key_in_use()
        version = body.get("version")
        if not isinstance(version, str) or h.parse_version(version) is None:
            return _error(400, "Say which Winglet version to install, like 0.10.7.")
        refusal = await self._fresh_owner(request, device)
        if refusal is not None:
            return refusal
        try:
            release = await asyncio.to_thread(h.latest_release, True)  # looked up afresh: never trust a ten-minute-old answer here
        except Exception as exc:
            logger.info("[winglet] release lookup before an update failed: %s", exc)
            return _error(503, "Couldn't reach GitHub to check the release. Nothing was changed.")
        if not release:
            return _error(409, "There is no published Winglet release to install.")
        if version != release["version"]:
            return _error(409, f"Winglet {version} isn't the newest release (that is {release['version']}). Check for updates again.")
        if not h.is_newer(release["version"], VERSION):
            return _error(409, f"Winglet is already on {VERSION}. Only a newer version can be installed.")
        needs = release.get("requires_hermes")
        if h.hermes_supports(needs, self.hermes_version()) is False:
            return _error(409, f"Winglet {version} needs Hermes {needs}, and this server runs {self.hermes_version()}. Update Hermes first.")
        refusal = await self._fresh_owner(request, device)
        if refusal is not None:
            return refusal
        detail = {"from": VERSION, "to": version, "message": "Backing up before the update…"}
        job = await self._begin_job(request, device, "winglet_update", detail, body=body)
        if isinstance(job, web.Response):
            return job
        self.audit("system.update", device, f"started a Winglet update to {version}")
        self._spawn(self._run_winglet_update(job["id"], h, release))
        return _json({"job": job}, status=202)

    async def _begin_job(self, request: web.Request, device: Dict[str, Any], kind: str, detail: Dict[str, Any],
                         body: Optional[Dict[str, Any]] = None):
        """Start a job, or return the one a retried request already started. One at a time."""
        body = body if body is not None else await self._body(request)
        key = str(body.get("idempotency_key") or "")[:64] or None
        if key:
            existing = self.store.job_by_key(key)
            if existing is not None:
                return _json({"job": existing}, status=202) if existing["kind"] == kind else _key_in_use()
        busy = self._busy_job()
        if busy is not None:
            return _json({"error": "Something else is already in progress. Wait for it to finish.", "job": busy}, status=409)
        job, _ = self.store.create_job(kind, device_id=device["id"], idem_key=key, detail={**detail, "boot": self.boot_id})
        await self._job_event(job)
        return job

    async def _job_event(self, job: Optional[Dict[str, Any]]) -> None:
        if job is not None:
            await self.broadcast({"type": "system.job", "job": job})

    async def _finish_job(self, job_id: str, state: str, message: str, **detail: Any) -> None:
        await self._job_event(self.store.update_job(job_id, state=state, message=message, finished_at=time.time(), **detail))

    async def _restart_soon(self, job_id: str, h: Any) -> None:
        await asyncio.sleep(RESTART_DELAY_SECONDS)  # let the response and the job event reach the phone
        try:
            pid = await asyncio.to_thread(h.spawn_restart)
        except Exception as exc:
            logger.warning("[winglet] restart failed", exc_info=True)
            await self._finish_job(job_id, "failed", f"The restart couldn't start: {_clip(str(exc), 300)}")
            return
        await self._job_event(self.store.update_job(job_id, pid=pid, message="Restarting. Back in a moment…"))

    async def _run_hermes_update(self, job_id: str, h: Any) -> None:
        try:
            started = await h.start_hermes_update()
        except Exception as exc:
            logger.warning("[winglet] hermes update failed to start", exc_info=True)
            await self._finish_job(job_id, "failed", f"The update couldn't start: {_clip(str(exc), 300)}")
            return
        if not started.get("ok"):
            await self._finish_job(job_id, "failed", str(started.get("message") or "This install can't update itself."),
                                   command=str(started.get("update_command") or ""))
            return
        await self._job_event(self.store.update_job(job_id, action_id=started.get("action_id") or "",
                                                    message="Updating Hermes. This can take a few minutes…"))
        # Hermes restarts the gateway when it's done, which ends this process; the next one finishes
        # the job in reconcile_jobs. If it doesn't restart, the update's own status says how it went.
        deadline = time.monotonic() + UPDATE_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(3)
            try:
                status = await h.hermes_update_status()
            except Exception:
                continue
            if status.get("running") or status.get("exit_code") is None:
                self.store.update_job(job_id, lines=list(status.get("lines") or [])[-12:])
                continue
            ok = status.get("exit_code") == 0
            await self._finish_job(job_id, "succeeded" if ok else "failed",
                                   "Hermes is up to date." if ok else "The update didn't finish. Its log is below.",
                                   lines=list(status.get("lines") or [])[-20:])
            return
        await self._finish_job(job_id, "unknown", "The update is taking too long to report back. Check the server.")

    async def _run_winglet_update(self, job_id: str, h: Any, release: Dict[str, Any]) -> None:
        """Safety net, install, check, then (and only then) restart so the new code loads. Every failure undoes the
        install and stops: nothing on a failure path restarts the gateway, because Kraig does that himself."""
        to = release["version"]
        verified_asset = release.pop("_verified_asset", None)
        try:
            prepared = await asyncio.to_thread(h.begin_update, release, VERSION)
        except Exception as exc:
            logger.warning("[winglet] update safety net failed", exc_info=True)
            await self._finish_job(job_id, "failed", f"The update didn't start, and nothing was changed: {_clip(str(exc), 300)}")
            return
        try:
            await asyncio.to_thread(self_update.write_marker, from_version=VERSION, to_version=to,
                                    backup=prepared["backup"], home=self.update_home)
        except Exception as exc:
            logger.warning("[winglet] update marker could not be written", exc_info=True)
            await self._abandon_update(job_id, h, prepared,
                                       f"The update didn't start because its rollback marker could not be written: {_clip(str(exc), 300)}.",
                                       [])
            return
        try:
            await self._job_event(self.store.update_job(job_id, backup=Path(prepared["backup"]).name, message=f"Installing Winglet {to}…"))
            try:
                code, lines = await h.install_release(release["sha"])
            except Exception as exc:
                code, lines = -1, [f"The install couldn't start: {_clip(str(exc), 300)}"]
            if code == 0 and not await asyncio.to_thread(h.installed_version_is, to):
                code, lines = 1, [*lines[-10:], f"The install finished, but the plugin is not at {to}."]
            if code == 0 and isinstance(verified_asset, dict) and verified_asset.get("bytes"):
                try:
                    ok, why = await asyncio.to_thread(
                        self_update.verify_installed_plugin,
                        Path(__file__).resolve().parent, verified_asset["bytes"], verified_asset.get("manifest"))
                except Exception as exc:
                    ok, why = False, f"the installed plugin could not be checked: {_clip(str(exc), 300)}"
                if not ok:
                    code, lines = 1, [*lines[-10:], why]
            if code != 0:
                await self._abandon_update(job_id, h, prepared, "The install didn't finish.", lines)
                return
            # The watchdog scripts ship with the plugin; an update that changes
            # them must refresh the copies systemd runs, not only winglet setup.
            try:
                await asyncio.to_thread(self_update.refresh_watchdog_scripts, self.update_home)
            except Exception:
                logger.info("[winglet] could not refresh the update watchdog scripts", exc_info=True)
            await self._job_event(self.store.update_job(job_id, lines=lines[-12:]))
        except Exception as exc:
            logger.warning("[winglet] update stopped before the restart", exc_info=True)
            await self._abandon_update(job_id, h, prepared, f"The update stopped: {_clip(str(exc), 300)}.", [])
            return
        await self._restart_when_quiet(job_id, h, prepared, to)

    async def _restart_when_quiet(self, job_id: str, h: Any, prepared: Dict[str, Any], to: str) -> None:
        """The install worked. Restart the gateway now if no chat is running; otherwise leave the new files in place, say
        so, and restart when the chats have finished (at most RESTART_WAIT_SECONDS). The rollback clock starts only at
        the restart: while waiting, the cron watch is held off with a lease the hub renews every poll, so it never rolls
        back a healthy update that is merely waiting. Every failure undoes the install and stops: no failure restarts."""
        minutes = max(1, round(RESTART_WAIT_SECONDS / 60))
        give_up = time.monotonic() + RESTART_WAIT_SECONDS
        waited, tries, last_snapshot = False, 0, time.monotonic()
        asked = False  # once a restart has been asked for, nothing here may undo the install: the new code may be loading
        while True:
            try:
                quiet = await self._is_quiet(h)
                if quiet and waited:
                    await asyncio.to_thread(h.snapshot_database, prepared)  # a rollback must not undo the chats written while waiting
                    last_snapshot = time.monotonic()
                    quiet = await self._is_quiet(h)  # a chat may have started while the copy was made
                if quiet:
                    if not await asyncio.to_thread(h.arm_deadline, prepared):
                        await self._finish_gone(job_id)
                        return
                    await self._job_event(self.store.update_job(job_id, phase="restarting", message="Installed. Restarting to load it…"))
                    await asyncio.sleep(RESTART_DELAY_SECONDS)  # let the job event reach the phone
                    pid = await asyncio.to_thread(h.restart_update, prepared)
                    if pid is None:
                        await self._finish_gone(job_id)
                        return
                    tries, asked = tries + 1, True
                    await self._job_event(self.store.update_job(job_id, pid=pid, message="Restarting. Back in a moment…"))
                    if not await self._hold_through_restart(job_id, h, prepared):
                        return
                    # Still here: Hermes did not restart the gateway (it refuses while sessions are live).
                    if tries >= MAX_RESTART_TRIES or time.monotonic() >= give_up:
                        await self._abandon_update(job_id, h, prepared, "Hermes would not restart the gateway, which it refuses while chats are running, "
                                                   "so the new version was never loaded. Try again when it is quiet.", [])
                        return
                    waited = True
                    await self._job_event(self.store.update_job(job_id, phase="restart_pending",
                                                                message=f"Installed. Hermes didn't restart the gateway because chats are running; I'll try again when they finish."))
                    continue
                if not waited:
                    waited = True
                    note = (f"Winglet {to} is installed but not running yet. The gateway will restart by itself once the running chats have "
                            f"finished (I will wait up to {minutes} minutes). You can also restart it yourself at any time.")
                    if not await asyncio.to_thread(h.hold_lease, prepared, note):
                        await self._finish_gone(job_id)
                        return
                    await self._job_event(self.store.update_job(
                        job_id, phase="restart_pending", wait_until=time.time() + RESTART_WAIT_SECONDS,
                        message=(f"Winglet {to} is installed. The gateway will restart by itself once the running chats have finished "
                                 f"(I'll wait up to {minutes} minutes), or you can restart it yourself.")))
                if time.monotonic() >= give_up:
                    await self._abandon_update(job_id, h, prepared, f"Chats were still running after {minutes} minutes, so the new version was never loaded. "
                                               "Try again when it is quiet.", [])
                    return
                await asyncio.sleep(RESTART_POLL_SECONDS)
                if not await asyncio.to_thread(h.hold_lease, prepared):
                    await self._finish_gone(job_id)
                    return
                if time.monotonic() - last_snapshot >= SNAPSHOT_EVERY_SECONDS:
                    last_snapshot = time.monotonic()
                    try:
                        await asyncio.to_thread(h.snapshot_database, prepared)
                    except Exception:
                        logger.info("[winglet] could not refresh the database copy while waiting", exc_info=True)
            except asyncio.CancelledError:
                raise  # the gateway is going down: this is the restart working
            except Exception as exc:
                logger.warning("[winglet] update stopped while waiting to restart", exc_info=True)
                if asked:
                    return  # the restart was asked for: leave the install and the watch exactly as they are
                await self._abandon_update(job_id, h, prepared, f"The restart couldn't be arranged: {_clip(str(exc), 300)}.", [])
                return

    async def _is_quiet(self, h: Any) -> bool:
        """Nothing is running or queued in any bot. Not being able to tell is not quiet."""
        busy = await self._update_busy(h)
        return not busy["bots"] and not busy["unknown"]

    async def _hold_through_restart(self, job_id: str, h: Any, prepared: Dict[str, Any]) -> bool:
        """After the restart was asked for: keep the rollback off while the gateway may still be draining. True if this
        process is still alive when the grace period ends (the restart did not happen); False if the update is over."""
        end = time.monotonic() + RESTART_GRACE_SECONDS
        while time.monotonic() < end:
            await asyncio.sleep(RESTART_POLL_SECONDS)
            if not await asyncio.to_thread(h.hold_lease, prepared):
                await self._finish_gone(job_id)
                return False
        return True

    def _record_pre_swap_failure(self, version: str) -> None:
        """A download/digest/manifest failure never swapped the code: retry it."""
        try:
            self_update.note_failure(version, self.update_home, count_as_attempt=True)
        except Exception:
            logger.debug("[winglet] could not record the failed download", exc_info=True)

    def _record_failed_release(self, *, kind: str = "rollback") -> None:
        """Keep the failed version on disk even if the database is restored underneath us."""
        try:
            marker = self_update.read_marker(self.update_home)
            to = marker.get("to") if isinstance(marker, dict) else None
            if isinstance(to, str) and to:
                self_update.note_failure(to, self.update_home, kind=kind)
        except Exception:
            logger.debug("[winglet] could not record the failed release", exc_info=True)

    async def _finish_gone(self, job_id: str) -> None:
        # The new code never ran (the files were put back before the restart), so this is a transient
        # failure like _abandon_update, not a version that installed and failed: it may retry.
        self._record_failed_release(kind="transient")
        try:
            await asyncio.to_thread(self_update.clear_marker, self.update_home)
        except Exception:
            logger.debug("[winglet] update marker could not be cleared", exc_info=True)
        await self._finish_job(job_id, "failed", "The previous version was already put back before the restart, so nothing was restarted. "
                                                 "Details were sent to your Telegram.")

    async def _abandon_update(self, job_id: str, h: Any, prepared: Dict[str, Any], why: str, lines: List[str]) -> None:
        """Undo a failed install (files and install record; the new code never ran, so the database stays) and say what
        happened. This never restarts the gateway."""
        self._record_failed_release(kind="transient")
        try:
            await asyncio.to_thread(self_update.clear_marker, self.update_home)
        except Exception:
            logger.debug("[winglet] update marker could not be cleared", exc_info=True)
        try:
            await asyncio.to_thread(h.cancel_update, prepared)
            message = f"{why} The previous version was put back, and the gateway was not restarted."
        except Exception as exc:
            logger.warning("[winglet] could not undo a failed update", exc_info=True)
            message = (f"{why} I could not put the old version back automatically ({_clip(str(exc), 200)}). "
                       f"The backup is {Path(prepared['backup']).name} in the backups folder. The gateway was not restarted.")
        await self._finish_job(job_id, "failed", message, lines=lines[-20:])

    async def reconcile_jobs(self) -> None:
        """Finish the jobs an earlier process started: a restart or update that ended it is done now."""
        h = self.hermes
        settled = None
        if h is not None:  # the new version confirming itself (or learning it was rolled back) happens whether or not a job remembers it
            try:
                settled = await asyncio.to_thread(h.settle_pending_update, VERSION)
            except Exception:
                logger.debug("[winglet] pending update could not be settled", exc_info=True)
        outcome = (settled or {}).get("outcome")
        for job in self.store.list_jobs(running=True, limit=50):
            if job["detail"].get("boot") == self.boot_id:
                continue
            kind, detail = job["kind"], job["detail"]
            if kind == "restart":
                await self._finish_job(job["id"], "succeeded", "Back online.")
            elif kind == "winglet_update":
                previous, target = detail.get("from"), detail.get("to")
                # A marker describes one update, not every job left by a previous process.
                ours = settled and settled.get("from") == previous and settled.get("to") == target
                if ours and outcome == "rolled_back":
                    state, message = "failed", (f"The new version did not start, so Winglet {settled.get('from')} was put back. "
                                                f"Details were sent to your Telegram. Winglet did not restart the gateway.")
                elif ours and outcome == "rollback_failed":
                    state, message = "failed", ("The new version did not start, and I could not put the old one back automatically. "
                                                "The backup is in the backups folder on the server; details were sent to your Telegram.")
                elif not previous or not target:
                    state, message = "unknown", "The server restarted, but the starting or requested Winglet version was not recorded."
                elif previous == VERSION:
                    state, message = "failed", f"The server restarted, but Winglet is still at version {VERSION}."
                elif target != VERSION:
                    state, message = "failed", f"The server is running Winglet {VERSION}, not the requested version {target}."
                else:
                    state, message = "succeeded", f"Updated to Winglet {VERSION}."
                await self._finish_job(job["id"], state, message, running_version=VERSION)
            elif kind == "hermes_update":
                now = self.hermes_version() or ""
                state, message, lines = "unknown", "The server restarted, but the update didn't report how it went.", []
                if h is not None:
                    try:
                        status = await h.hermes_update_status()
                    except Exception:
                        status = {}
                    lines = list(status.get("lines") or [])[-20:]
                    receipt = status.get("receipt") or {}
                    ours = detail.get("action_id") and status.get("action_id") == detail.get("action_id")
                    recent = _iso_ts(receipt.get("started_at")) >= job["created_at"] - 5
                    if ours or recent:
                        outcome = receipt.get("outcome")
                        code = status.get("exit_code") if ours else receipt.get("exit_code")
                        if (outcome and outcome != "success") or (code is not None and code != 0):
                            state, message = "failed", "The update didn't finish. Its log is below."
                        elif outcome == "success" or code == 0:
                            state, message = "succeeded", "Hermes is up to date."
                if state == "unknown" and detail.get("from") and now and now != detail.get("from"):
                    state, message = "succeeded", "Hermes is up to date."
                await self._finish_job(job["id"], state, message, to=now, lines=lines)
            else:
                await self._finish_job(job["id"], "unknown", "Interrupted.")

    def expire_jobs(self, now: Optional[float] = None) -> None:
        """A job that never reported back (the server didn't come up again on its own) stops spinning."""
        cutoff = (now or time.time()) - UPDATE_TIMEOUT_SECONDS - 60
        for job in self.store.list_jobs(running=True, limit=50):
            if job["updated_at"] < cutoff:
                self.store.update_job(job["id"], state="unknown", message="This never reported back. Check the server.",
                                      finished_at=time.time())

    async def h_jobs(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json({"jobs": self.store.list_jobs(limit=10)})

    async def h_job(self, request: web.Request) -> web.Response:
        self._require(request)
        job = self.store.get_job(request.match_info["job_id"])
        return _json({"job": job}) if job else _error(404, "no such job")

    async def h_system_updates(self, request: web.Request) -> web.Response:
        """Is a newer Hermes or Winglet available? The lookups are remembered ten minutes unless forced; who is busy,
        and whether the running Hermes suits the newest release, are worked out fresh each time."""
        self._require(request)
        h = self._need_hermes()
        force = request.query.get("force") in ("1", "true")
        cached = self._update_check
        if cached and not force and time.monotonic() - cached["at"] < UPDATE_CHECK_SECONDS:
            data = cached["data"]
        else:
            try:
                hermes = await h.check_hermes_update(force=force)
            except Exception as exc:
                logger.info("[winglet] hermes update check failed: %s", exc)
                hermes = {"error": "Couldn't check for a Hermes update."}
            data = {"hermes": hermes, "winglet": await self._winglet_release_status(h, force), "checked_at": time.time()}
            self._update_check = {"at": time.monotonic(), "data": data}
        winglet = dict(data["winglet"])
        release = winglet.get("latest_release")
        winglet["requires_hermes_ok"] = h.hermes_supports(release.get("requires_hermes"), self.hermes_version()) if release else None
        winglet["busy"] = await self._update_busy(h)
        return _json({**data, "winglet": winglet})

    async def _winglet_release_status(self, h: Any, force: bool) -> Dict[str, Any]:
        """Winglet's own answer from its GitHub releases. Hermes's run_checks is not asked: it reports "provenance
        drift" for every sub-directory install, so it can never say whether something newer exists."""
        status: Dict[str, Any] = {"version": VERSION, "current": VERSION, "latest": None, "latest_release": None}
        try:
            release = await asyncio.to_thread(h.latest_release, force)
        except Exception as exc:
            logger.info("[winglet] winglet update check failed: %s", exc)
            return {**status, "update_available": None, "reason": "Couldn't check for a Winglet update."}
        if release:
            status.update(latest=release["version"], latest_release=release)
        return {**status, "update_available": h.is_newer(release["version"], VERSION) if release else False, "reason": ""}

    async def _update_busy(self, h: Any) -> Dict[str, Any]:
        """Which bots a restart would interrupt right now. The phone warns; the server does not block."""
        try:
            activity = await self.refresh_bot_activity(fresh=True) if self.activity_provider is not None else None
            return h.busy_bots(activity)
        except Exception:
            logger.debug("[winglet] busy list unavailable", exc_info=True)
            return {"bots": [], "unknown": True}

    async def h_logs(self, request: web.Request) -> web.Response:
        self._require(request)
        q = request.query
        try:
            lines = int(q.get("lines") or 300)
        except ValueError:
            return _error(400, "lines must be a number")
        data = await self._call(self._need_hermes().read_log, q.get("file") or "agent", lines=lines,
                                level=(q.get("level") or "").upper(), query=(q.get("q") or "")[:200])
        return _json(data)

    def _routine_history_actor(self, request):
        device = self._device(request)
        if device is None: raise web.HTTPUnauthorized()
        if device.get('role') != 'owner': raise web.HTTPForbidden()
        bot, problem = self._requested_bot(request, device)
        if problem is not None or bot != _BOT.get(): raise web.HTTPForbidden()
        return device

    async def _sync_routine_history(self, routine_id=None):
        # Keep source snapshots in commit order across HTTP, delivery and reconciliation.
        async with self._routine_history_lock:
            source = await self._call(self._need_hermes().routine_history_source, routine_id)
            task = asyncio.create_task(asyncio.to_thread(self.routine_history.sync, _BOT.get(), source))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task  # Drain an already dispatched SQLite write before shutdown closes it.
                raise

    async def h_schedule(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json({"routines": await self._call(self._need_hermes().list_schedule)})

    async def h_schedule_parse(self, request: web.Request) -> web.Response:
        """Preview a schedule as it's typed: "every weekday at 9am" → when it next runs."""
        self._require(request)
        text = str((await self._body(request)).get("schedule") or "").strip()
        if not text or len(text) > 200:
            return _error(400, "Say when it should run, like \"every day at 8am\".")
        return _json(await self._call(self._need_hermes().parse_schedule, text))

    @staticmethod
    def _routine_fields(body: Dict[str, Any], *, partial: bool) -> Dict[str, str]:
        out = {}
        for key, limit in (("name", 120), ("prompt", MAX_ROUTINE_PROMPT), ("schedule", 200)):
            if key in body or not partial:
                value = str(body.get(key) or "").strip()
                if len(value) > limit:
                    raise web.HTTPBadRequest(text=json.dumps({"error": f"The {key} is too long."}), content_type="application/json")
                if not value:
                    raise web.HTTPBadRequest(text=json.dumps({"error": f"The {key} is required."}), content_type="application/json")
                out[key] = value
        return out

    async def h_routine_create(self, request: web.Request) -> web.Response:
        device = self._require(request)
        fields = self._routine_fields(await self._body(request), partial=False)
        routine = await self._call(self._need_hermes().create_routine, fields["name"], fields["prompt"], fields["schedule"])
        self.audit("routine.create", device, f"{routine.get('name') or 'routine'} · {routine.get('schedule_display') or ''}")
        return _json({"routine": routine})

    async def h_routine_edit(self, request: web.Request) -> web.Response:
        device = self._require(request)
        if self.routine_history is not None:
            try: await self._sync_routine_history(request.match_info["routine_id"])
            except Exception: return _error(503, "History could not be preserved. Retry when the scheduler store is available.")
        fields = self._routine_fields(await self._body(request), partial=True)
        if not fields:
            return _error(400, "nothing to change")
        if self.routine_history is not None: device = self._routine_history_actor(request)
        routine = await self._call(self._need_hermes().change_routine, request.match_info["routine_id"], "update", fields)
        if routine is None:
            return _error(404, "no such routine")
        self.audit("routine.edit", device, f"{routine.get('name') or 'routine'}: changed {', '.join(sorted(fields))}")
        return _json({"routine": routine})

    async def h_routine_delete(self, request: web.Request) -> web.Response:
        device = self._require(request)
        if self.routine_history is not None:
            try: await self._sync_routine_history(request.match_info["routine_id"])
            except Exception: return _error(503, "History could not be preserved. Retry when the scheduler store is available.")
        if self.routine_history is not None: device = self._routine_history_actor(request)
        result = await self._call(self._need_hermes().change_routine, request.match_info["routine_id"], "delete")
        if not (result or {}).get("deleted"):
            return _error(404, "no such routine")
        if self.routine_history is not None:
            self.routine_history.archive(_BOT.get(), request.match_info["routine_id"])
        self.audit("routine.delete", device, request.match_info["routine_id"])
        return _json({"ok": True})

    async def h_routine_action(self, request: web.Request) -> web.Response:
        device = self._require(request)
        action = request.match_info["action"]
        if action not in ("pause", "resume", "run"):
            return _error(404, "unknown action")
        routine = await self._call(self._need_hermes().change_routine, request.match_info["routine_id"], action)
        if routine is None:
            return _error(404, "no such routine")
        verb = {"pause": "paused", "resume": "resumed", "run": "ran now"}[action]
        self.audit(f"routine.{action}", device, f"{routine.get('name') or 'routine'} {verb}")
        return _json({"routine": routine})

    # -- abilities: skills, toolsets, MCP servers -------------------------------------------

    def _ability_name(self, request: web.Request) -> str:
        name = request.match_info["name"]
        if not _ABILITY_NAME.match(name):
            raise web.HTTPNotFound(text=json.dumps({"error": "not found"}), content_type="application/json")
        return name

    # -- sessions: past conversations on every platform, read-only ---------------------------------

    @staticmethod
    def _has(hermes, check: str) -> bool:
        try:
            return bool(getattr(hermes, check)())
        except Exception:
            return False

    async def h_sessions(self, request: web.Request) -> web.Response:
        self._require(request)
        try:
            limit = min(max(int(request.query.get("limit") or 30), 1), 100)
            offset = max(int(request.query.get("offset") or 0), 0)
        except ValueError:
            return _error(400, "limit and offset must be numbers")
        return _json(await self._call(self._need_hermes().list_sessions, limit, offset))

    async def h_session_search(self, request: web.Request) -> web.Response:
        self._require(request)
        query = request.query.get("q", "").strip()
        if not query:
            return _json({"results": []})
        if len(query) > 200:
            return _error(400, "That search is too long.")
        return _json({"results": await self._call(self._need_hermes().search_sessions, query)})

    async def h_session(self, request: web.Request) -> web.Response:
        self._require(request)
        session_id = request.match_info["session_id"]
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", session_id):
            return _error(404, "No such session.")
        return _json(await self._call(self._need_hermes().session_transcript, session_id))

    async def h_skills(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json({"skills": await self._call(self._need_hermes().list_skills)})

    async def h_skill_catalog(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json({"skills": await self._call(self._need_hermes().skill_catalog)})

    async def h_skill_content(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json(await self._call(self._need_hermes().skill_content, self._ability_name(request)))

    async def h_skill_toggle(self, request: web.Request) -> web.Response:
        device = self._require(request)
        name = self._ability_name(request)
        enabled = self._required_bool(await self._body(request), "enabled")
        await self._call(self._need_hermes().set_skill_enabled, name, enabled)
        self.audit("skill.toggle", device, f"{name} turned {'on' if enabled else 'off'}")
        return _json({"ok": True, "name": name, "enabled": enabled})

    async def h_skill_install(self, request: web.Request) -> web.Response:
        """Install one of Hermes's official skills, as a job: it runs `hermes skills install`."""
        device = self._require(request)
        h = self._need_hermes()
        body = await self._body(request)
        identifier = str(body.get("identifier") or "")
        skill = next((s for s in await self._call(h.skill_catalog) if s["identifier"] == identifier), None)
        if skill is None:
            return _error(400, "Only Hermes's official skills can be installed from the app.")
        name = skill["name"]
        job = await self._begin_job(request, device, "skill_install", {"skill": name, "message": f"Installing {name}…"},
                                    body=body)
        if isinstance(job, web.Response):
            return job
        self.audit("skill.install", device, f"installed {identifier}")
        self._spawn(self._follow_action(job["id"], lambda: h.start_skill_install(identifier), h.finish_skill_action,
                                        f"{name} is installed.", f"{name} didn't install. Its output is below."))
        return _json({"job": job}, status=202)

    async def h_skill_uninstall(self, request: web.Request) -> web.Response:
        device = self._require(request)
        h = self._need_hermes()
        name = self._ability_name(request)
        skill = next((s for s in await self._call(h.list_skills) if s["name"] == name), None)
        if skill is None:
            return _error(404, "There's no skill by that name.")
        if skill["provenance"] != "hub":
            return _error(400, "This skill comes with Hermes. Turn it off instead.")
        job = await self._begin_job(request, device, "skill_uninstall", {"skill": name, "message": f"Removing {name}…"})
        if isinstance(job, web.Response):
            return job
        self.audit("skill.uninstall", device, f"removed {name}")
        self._spawn(self._follow_action(job["id"], lambda: h.start_skill_uninstall(name), h.finish_skill_action,
                                        f"{name} is removed.", f"{name} wasn't removed. Its output is below."))
        return _json({"job": job}, status=202)

    async def _follow_action(self, job_id: str, start: Callable[[], Awaitable[Optional[str]]],
                             after: Optional[Callable[[], None]], done: str, failed: str) -> None:
        """Run a Hermes background action (an install) as a job, until it exits."""
        h = self._need_hermes()
        try:
            action = await start()
        except Exception as exc:
            logger.warning("[winglet] action failed to start", exc_info=True)
            await self._finish_job(job_id, "failed", _clip(str(exc), 300) or failed)
            return
        if action:
            self.store.update_job(job_id, action=action)
            deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
            status: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                await asyncio.sleep(ACTION_POLL_SECONDS)
                try:
                    status = await h.action_status(action)
                except Exception:
                    continue
                if not status.get("running") and status.get("exit_code") is not None:
                    break
                self.store.update_job(job_id, lines=list(status.get("lines") or [])[-12:])
            else:
                await self._finish_job(job_id, "unknown", "This is taking too long to report back. Check the server.")
                return
            if status.get("exit_code") != 0:
                await self._finish_job(job_id, "failed", failed, lines=list(status.get("lines") or [])[-20:])
                return
        if after is not None:
            await asyncio.to_thread(after)
        # The installer's output (its security scan) only matters when something went wrong.
        await self._finish_job(job_id, "succeeded", done, lines=[])

    def member_tools(self) -> Dict[str, Any]:
        """Whether members' tools are limited, and to what. Off until an owner turns it on."""
        try:
            saved = json.loads(self.store.get_kv("member_tools") or "{}")
        except ValueError:
            saved = {}
        toolsets = saved.get("toolsets")
        return {"limited": bool(saved.get("limited")), "mcp": bool(saved.get("mcp")),
                "toolsets": [str(t) for t in toolsets] if isinstance(toolsets, list) else list(MEMBER_TOOLSETS)}

    def member_toolsets(self, device_id: str) -> Optional[List[str]]:
        """The tools a turn from this device may use: None for an owner, or for a member while their tools
        aren't limited. A device that isn't paired any more gets none. This decides what a turn may do, so it
        reads the device fresh: a demotion from the CLI must not leave the old role's tools for two seconds."""
        device = self.current_device(device_id, fresh=True)
        if device is not None and device["role"] == "owner":
            return None
        limits = self.member_tools()
        if device is not None and not limits["limited"]:
            return None
        h = self._need_hermes()
        if device is None:
            return list(h.NO_TOOLS)
        return h.member_toolsets(limits["toolsets"], limits["mcp"])

    async def h_toolsets(self, request: web.Request) -> web.Response:
        self._require(request)
        h = self._need_hermes()
        return _json({"toolsets": await self._call(h.toolsets), "approvals": await self._call(h.approval_mode),
                      "members": {**self.member_tools(), "can_limit": self.limits_members}})

    async def h_toolset_toggle(self, request: web.Request) -> web.Response:
        device = self._require(request)
        name = self._ability_name(request)
        enabled = self._required_bool(await self._body(request), "enabled")
        await self._call(self._need_hermes().set_toolset, name, enabled)
        self.audit("toolset.toggle", device, f"{name} turned {'on' if enabled else 'off'}")
        return _json({"ok": True, "name": name, "enabled": enabled})

    async def h_approvals(self, request: web.Request) -> web.Response:
        """How risky commands are approved: ask an owner (manual), let a model decide the low-risk ones
        (smart), or never ask (off)."""
        device = self._require(request)
        mode = str((await self._body(request)).get("mode") or "")
        await self._call(self._need_hermes().set_approval_mode, mode)
        self.audit("approvals.mode", device, f"approvals set to {mode}")
        return _json({"ok": True, "approvals": mode})

    async def h_member_tools(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        toolsets = body.get("toolsets")
        if not isinstance(toolsets, list) or not all(isinstance(t, str) and _ABILITY_NAME.match(t) for t in toolsets):
            return _error(400, "toolsets must be a list of toolset names")
        if "limited" in body and not isinstance(body["limited"], bool):
            return _error(400, "limited must be true or false")
        if "mcp" in body and not isinstance(body["mcp"], bool):
            return _error(400, "mcp must be true or false")
        if body.get("limited") and not self.limits_members:
            return _error(400, "This version of Hermes can't limit what members use. Update Hermes to turn this on.")
        known = {t["name"] for t in await self._call(self._need_hermes().toolsets)}
        limits = {"limited": bool(body.get("limited")), "mcp": bool(body.get("mcp")),
                  "toolsets": sorted(set(toolsets) & known)}
        self.store.set_kv("member_tools", json.dumps(limits))
        summary = ("limited members to " + (", ".join(limits["toolsets"]) or "no tools")
                   + (" and MCP servers" if limits["mcp"] else "")) if limits["limited"] else "gave members the same tools"
        self.audit("members.tools", device, summary)
        return _json({"members": limits})

    async def h_mcp(self, request: web.Request) -> web.Response:
        self._require(request)
        servers = await self._call(self._need_hermes().mcp_servers)
        return _json({"servers": servers, "needs_reload": self.mcp_changed, "can_reload": self.reload_mcp is not None})

    async def h_mcp_catalog(self, request: web.Request) -> web.Response:
        self._require(request)
        return _json(await self._call(self._need_hermes().mcp_catalog))

    def _secrets_refused(self, device: Dict[str, Any]) -> Optional[web.Response]:
        if device["platform"] == "web" and self.connection.get("mode") == "quick" \
                and os.environ.get("WINGLET_ALLOW_WEB_SECRETS", "").lower() not in ("1", "true", "yes", "on"):
            # Over the automatic tunnel the web app's own code passes through Cloudflare, so it can't
            # promise a typed key stays private. The Android app can; so can a direct connection.
            return _error(403, "For your security, add API keys from the Android app or over a direct connection. "
                               "To allow it from the web app anyway, set WINGLET_ALLOW_WEB_SECRETS=true on the server.")
        return None

    async def h_mcp_install(self, request: web.Request) -> web.Response:
        """Add a server from Hermes's catalog. Any keys it needs arrive sealed to the server key."""
        device = self._require(request)
        h = self._need_hermes()
        body = await self._body(request)
        name = str(body.get("name") or "")
        entry = next((e for e in (await self._call(h.mcp_catalog))["entries"] if e["name"] == name), None)
        if entry is None:
            return _error(404, "That server isn't in Hermes's catalog.")
        env: Dict[str, str] = {}
        if body.get("sealed"):
            refused = self._secrets_refused(device)
            if refused is not None:
                return refused
            try:
                data = self.keys.unseal_json(str(body["sealed"]), "mcp-env", device["id"])
            except (keys.SealError, ValueError):
                return _error(400, "The keys couldn't be opened. Make sure the app is up to date and try again.")
            values = data.get("env") if isinstance(data.get("env"), dict) else {}
            env = {str(k): str(v).strip() for k, v in values.items() if str(v).strip()}
        if any(len(v) > 4096 for v in env.values()):
            return _error(400, "One of those values is too long.")
        missing = [e["name"] for e in entry.get("required_env") or [] if e.get("required") and not env.get(e["name"])]
        if missing:
            return _error(400, f"{name} needs {', '.join(missing)}.")
        summary = f"added {name}" + (f" with {', '.join(sorted(env))}" if env else "")
        if entry.get("needs_install"):
            job = await self._begin_job(request, device, "mcp_install", {"server": name, "message": f"Adding {name}…"},
                                        body=body)
            if isinstance(job, web.Response):
                return job
            self.audit("mcp.add", device, summary)
            self._spawn(self._follow_action(job["id"], lambda: h.install_mcp(name, env), self._mark_mcp_changed,
                                            f"{name} is added.", f"{name} wasn't added. Its output is below."))
            return _json({"job": job}, status=202)
        await self._call(h.install_mcp, name, env)
        self.mcp_changed = True
        self.audit("mcp.add", device, summary)
        return _json({"ok": True, "needs_reload": True})

    async def h_mcp_custom(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        edit = request.method == "PUT"
        name = request.match_info.get("name") if edit else body.get("name")
        if not isinstance(name, str) or not _ABILITY_NAME.fullmatch(name):
            return _error(400, "Invalid server name.")
        if edit and body.get("name", name) != name:
            return _error(400, "A server cannot be renamed.")
        transport = body.get("transport")
        if transport == "http":
            url = body.get("url")
            try:
                if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\s\x00-\x1f\\]", url):
                    raise ValueError()
                parts = urlsplit(url)
                if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
                    raise ValueError()
                _ = parts.port
                if parts.scheme == "http":
                    host = parts.hostname.lower()
                    if host != "localhost":
                        ip = ipaddress.ip_address(host)
                        networks = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
                                    ipaddress.ip_network("192.168.0.0/16"), ipaddress.ip_network("fc00::/7"))
                        if not ip.is_loopback and not any(ip.version == net.version and ip in net for net in networks):
                            raise ValueError()
            except ValueError:
                return _error(400, "Use HTTPS, or HTTP with a loopback or private LAN address. URLs cannot contain credentials, queries or fragments.")
            auth = body.get("auth", "none")
            if auth not in ("none", "header"):
                return _error(400, "Custom servers support no sign-in or a header key. Configure OAuth through Hermes instead.")
            config = {"transport": "http", "url": url, "auth": auth}
        elif transport == "stdio":
            command, args = body.get("command"), body.get("args", [])
            if not isinstance(command, str) or not command.strip() or len(command) > 1024 or any(ord(c) < 32 for c in command) or not isinstance(args, list) or len(args) > 64 or any(not isinstance(a, str) or len(a) > 4096 or any(ord(c) < 32 for c in a) for a in args):
                return _error(400, "Enter a command and a list of arguments.")
            config = {"transport": "stdio", "command": command, "args": args}
        else:
            return _error(400, "Choose HTTP or stdio.")
        if any(key in body for key in ("env", "headers", "header_value")):
            return _error(400, "Secrets must be sealed.")
        secret_data = {}
        if body.get("sealed"):
            refused = self._secrets_refused(device)
            if refused is not None:
                return refused
            try:
                secret_data = self.keys.unseal_json(str(body["sealed"]), "mcp-env", device["id"])
            except (keys.SealError, ValueError):
                return _error(400, "The keys couldn't be opened.")
        if not isinstance(secret_data, dict) or set(secret_data) - {"env", "headers"}:
            return _error(400, "Invalid secrets.")
        for kind, values in secret_data.items():
            if not isinstance(values, dict) or len(values) > 32 or (kind == "env" and transport != "stdio") or (kind == "headers" and (transport != "http" or config.get("auth") != "header")):
                return _error(400, "Invalid secrets.")
            pattern = r"[A-Za-z_][A-Za-z0-9_]*" if kind == "env" else r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
            if any(not isinstance(k, str) or not re.fullmatch(pattern, k) or not isinstance(v, str) or not v or len(v) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in v) for k, v in values.items()):
                return _error(400, "Invalid secret name or value.")
        if transport == "http" and config["auth"] == "header" and not edit and not secret_data.get("headers"):
            return _error(400, "Enter a header key and value.")
        await self._call(self._need_hermes().save_custom_mcp, name, config, secret_data, edit)
        self.mcp_changed = True
        self.audit("mcp.edit" if edit else "mcp.add", device, f"{'updated' if edit else 'added'} {name}")
        return _json({"ok": True, "needs_reload": True})

    def _mark_mcp_changed(self) -> None:
        self.mcp_changed = True

    async def h_mcp_toggle(self, request: web.Request) -> web.Response:
        device = self._require(request)
        name = self._ability_name(request)
        enabled = self._required_bool(await self._body(request), "enabled")
        await self._call(self._need_hermes().set_mcp_enabled, name, enabled)
        self.mcp_changed = True
        self.audit("mcp.toggle", device, f"{name} turned {'on' if enabled else 'off'}")
        return _json({"ok": True, "name": name, "enabled": enabled, "needs_reload": True})

    async def h_mcp_remove(self, request: web.Request) -> web.Response:
        device = self._require(request)
        name = self._ability_name(request)
        await self._call(self._need_hermes().remove_mcp, name)
        self.mcp_changed = True
        self.audit("mcp.remove", device, f"removed {name}")
        return _json({"ok": True, "needs_reload": True})

    async def h_mcp_test(self, request: web.Request) -> web.Response:
        """Connect to a server and list its tools. It runs the server's command, so it's signed."""
        self._require(request)
        return _json(await self._call(self._need_hermes().test_mcp, self._ability_name(request)))

    async def h_mcp_reload(self, request: web.Request) -> web.Response:
        device = self._require(request)
        if self.reload_mcp is None:
            return _error(404, "This server can't do that yet.")
        message = await self._call(self.reload_mcp)
        self.mcp_changed = False
        self.audit("mcp.reload", device, "reconnected MCP servers")
        return _json({"ok": True, "message": message})

    async def h_mcp_sign_in(self, request: web.Request) -> web.Response:
        """Start signing in to a server: the app opens the returned page, which comes back here."""
        device = self._require(request)
        name = self._ability_name(request)
        body = await self._body(request)
        base = str(body.get("callback_base") or self.connection.get("url") or "").rstrip("/")
        if not _CALLBACK_BASE.match(base):
            return _error(400, "callback_base must be the address the app uses for this server")
        flow = await self._call(self._need_hermes().start_mcp_sign_in, name,
                                f"{base}/api/mcp/oauth/{quote(name, safe='')}")
        self.audit("mcp.sign_in", device, f"started signing in to {name}")
        return _json({"sign_in": flow})

    async def h_mcp_sign_in_status(self, request: web.Request) -> web.Response:
        self._require(request)
        flow = await self._call(self._need_hermes().mcp_sign_in, request.match_info["flow_id"])
        return _json({"sign_in": flow}) if flow else _error(404, "That sign-in has ended. Start again.")

    async def h_mcp_sign_in_cancel(self, request: web.Request) -> web.Response:
        self._require(request)
        await self._call(self._need_hermes().cancel_mcp_sign_in, request.match_info["flow_id"])
        return _json({"ok": True})

    async def h_mcp_callback(self, request: web.Request) -> web.Response:
        """Where a server's sign-in page sends the browser back. Only a sign-in this server started, with
        the exact state it was given, accepts it."""
        h = self.hermes
        q = request.query
        outcome = "expired" if h is None else await asyncio.to_thread(
            h.finish_mcp_sign_in, request.match_info["name"], code=q.get("code"), state=q.get("state"),
            error=q.get("error"), iss=q.get("iss"))
        title, text, status = {
            "ok": ("Signed in", "You can close this page and go back to Winglet.", 200),
            "denied": ("Sign-in cancelled", "Go back to Winglet to try again.", 400),
            "rejected": ("This link was already used", "Go back to Winglet to try again.", 409),
        }.get(outcome, ("This sign-in has expired", "Go back to Winglet and start again.", 404))
        return web.Response(text=SIGN_IN_PAGE.format(title=title, body=text), status=status,
                            content_type="text/html", headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                                                               "Referrer-Policy": "no-referrer"})

    # -- push ------------------------------------------------------------------------------

    @staticmethod
    def _notifiable(message: Dict[str, Any]) -> bool:
        from .message_policy import is_tool_progress
        meta = message.get("meta") or {}
        return (message.get("role") == "bot" and message.get("status") == "final"
                and meta.get("notify") is not False
                and not any(meta.get(k) for k in ("hidden", "picker", "activity", "status_key", "inbox_id", "routine"))
                and (bool(meta.get("attachments")) or (bool((message.get("text") or "").strip())
                                                       and not is_tool_progress(message.get("text") or ""))))

    def schedule_push(self, chat_id: str, message_id: str, *, final: bool) -> None:
        """Debounced per chat so a streamed reply produces one notification with the final text."""
        if not final:
            return
        task = self._push_tasks.pop(chat_id, None)
        if task is not None:
            task.cancel()
        self._push_tasks[chat_id] = asyncio.ensure_future(self._delayed_push(chat_id, message_id, PUSH_DEBOUNCE_SECONDS))

    async def _delayed_push(self, chat_id: str, message_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._push_tasks.pop(chat_id, None)
        message = self.store.get_message(message_id)
        if message is None or not self._notifiable(message) or not (message["text"].strip() or message.get("meta", {}).get("attachments")):
            return
        if message_id in self._pushed_messages:
            return
        self._pushed_messages[message_id] = None
        if len(self._pushed_messages) > 512:
            self._pushed_messages.pop(next(iter(self._pushed_messages)))
        chat = self.store.get_chat(chat_id) or {"title": chat_id}
        with self._bot_context(chat.get("bot") or None):
            bot = self.bot()["title"]
        title = bot if chat_id != HOME_CHAT_ID else f"{bot} · Report"
        if chat.get("kind") == "chat" and chat.get("title") not in ("", "General"):
            title = f"{bot} · {chat['title']}"
        await self.push_now({"title": title, "body": _clip(message["text"], 180) or "Sent an attachment", "url": self.chat_path(chat_id),
                             "kind": "message", "chat_id": chat_id}, tag=f"chat-{chat_id}")

    def chat_path(self, chat_id: str) -> str:
        """The app's route for a chat. Bots are told apart by server id; another bot on this server is
        `<server id>~<bot>`, as the app names it."""
        chat = self.store.get_chat(chat_id) or {}
        server = self.server_id() + (f"~{chat['bot']}" if chat.get("bot") else "")
        return f"/chat/{quote(server, safe='')}/{quote(chat_id, safe='')}"

    async def push_now(self, note: Dict[str, Any], *, tag: str, urgency: str = "normal",
                       item: Optional[Dict[str, Any]] = None, device_id: Optional[str] = None) -> Dict[str, int]:
        """Send ``note`` to every subscription (or only ``device_id``'s). Returns counts of deliveries the push
        services accepted, rejected, and dropped as expired (accepted is not proof the phone showed it)."""
        result = {"accepted": 0, "failed": 0, "expired": 0}
        subs = [sub for sub in self.store.list_push_subs() if device_id is None or sub["device_id"] == device_id]
        if not subs:
            return result
        client = await self._client()
        # Approvals are card-only unless a device opts into shade actions; the per-device payload
        # below carries the choices and signatures only for devices with that switch on.
        note = {**note, "tag": tag, "server_id": self.server_id()}
        chat = self.store.get_chat(str(note.get("chat_id") or "")) if note.get("chat_id") else None
        wanted: Dict[str, bool] = {}
        foreground = {meta["device"]["id"] for ws, meta in self._sockets.items()
                      if not ws.closed and meta.get("visible", True) and meta.get("device")}
        for device_key in {sub["device_id"] for sub in subs}:
            wanted[device_key] = (_push_for(self.store.get_device(device_key), chat, note)
                                  and _wants_push(self.store.get_push_prefs(device_key), note)
                                  and not (note.get("kind") == "message" and device_key in foreground))
        subs = [sub for sub in subs if wanted[sub["device_id"]] and sub["kind"] in ("webpush", "ntfy", encrypted_push.KIND)
                and (sub["kind"] == encrypted_push.KIND or self.store.get_kv(encrypted_push.policy_key(sub["device_id"])) != "1")]
        pem = self.vapid_private_key() if any(sub["kind"] in ("webpush", encrypted_push.KIND) for sub in subs) else ""

        # Approval buttons are per device: each phone gets its own short-lived signatures.
        shade_notes: Dict[str, Dict[str, Any]] = {}
        if item is not None and item.get("kind") == "approval":
            for device_key, should_push in wanted.items():
                if should_push:
                    shade_notes[device_key] = self._shade_notification(
                        note, item, self.store.get_device(device_key))

        async def deliver(sub: Dict[str, Any]) -> None:
            try:
                current = self.store.get_device(sub["device_id"])
                if current is None or (sub["kind"] == encrypted_push.KIND and
                    (encrypted_push.enrolled(self.store, sub["device_id"]) or {}).get("id") != sub["id"]):
                    return
                outgoing_note = shade_notes.get(sub["device_id"], note)
                if sub["kind"] == encrypted_push.KIND:
                    envelope = encrypted_push.seal(sub["data"]["key"], sub["data"]["kid"], self.server_id(), sub["device_id"], outgoing_note)
                    status = await webpush.send(client, sub["data"]["subscription"], envelope, pem, PUSH_SUBJECT, urgency=urgency)
                elif sub["kind"] == "webpush":
                    if not webpush.allowed_endpoint(sub["data"].get("endpoint", "")):
                        self.store.remove_push_sub(endpoint=sub["endpoint"], device_id=sub["device_id"])
                        result["expired"] += 1
                        return
                    outgoing = outgoing_note
                    if sub["data"].get("guard_v") == 1:
                        stamp = int(time.time())
                        outgoing = {**outgoing_note, "guard_v": 1, "id": secrets.token_hex(16), "issued": stamp,
                                    "expires": stamp + 86400, "device_id": sub["device_id"],
                                    "title": encrypted_push._clip(outgoing_note.get("title"), 180)}
                        if outgoing_note.get("kind") != "approval":
                            outgoing["body"] = encrypted_push._clip(outgoing_note.get("body"), encrypted_push.PUSH_BODY_LIMIT)
                    status = await webpush.send(client, sub["data"], outgoing, pem, PUSH_SUBJECT, urgency=urgency, topic=tag)
                else:
                    status = await self._send_ntfy(client, sub["data"], outgoing_note)
            except Exception as exc:
                logger.warning("[winglet] push delivery failed: %s", type(exc).__name__)
                result["failed"] += 1
                self._delivered[sub["id"]] = {"at": time.time(), "ok": False}
                return
            self._delivered[sub["id"]] = {"at": time.time(), "ok": status < 300}
            if status in (404, 410) and sub["kind"] in ("webpush", encrypted_push.KIND):
                self.store.remove_push_sub(endpoint=sub["endpoint"])
                result["expired"] += 1
            elif status >= 300:
                logger.warning("[winglet] %s push rejected with HTTP %s", sub["kind"], status)
                result["failed"] += 1
            else:
                result["accepted"] += 1

        # Every phone at once: one slow push service doesn't hold up the rest.
        await asyncio.gather(*(deliver(sub) for sub in subs))
        return result

    async def _client(self):
        if self._http is None:
            import httpx
            self._http = httpx.AsyncClient(timeout=15.0)
        return self._http

    async def aclose(self) -> None:
        if self.phone_tools is not None:
            for p in list(self.phone_tools.pending.values()):
                await self.phone_tools.finish(p, {"error": "restart"})
        if self.context_insights is not None:
            await self.context_insights.close()
        if self.rooms is not None:
            await self.rooms.close()
        if self.processes is not None:
            await self.processes.close()
        if self._recovery_task:
            self._recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recovery_task
            self._recovery_task = None
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.aclose()
            self._http = None

    def vapid_private_key(self) -> str:
        return self.store.secret("vapid_private_pem", webpush.generate_vapid_private_key)

    async def h_vapid(self, request: web.Request) -> web.Response:
        return _json({"public_key": webpush.vapid_public_key(self.vapid_private_key())})

    async def h_webpush_subscribe(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        sub = body.get("subscription") or body
        endpoint = str(sub.get("endpoint") or "") if isinstance(sub, dict) else ""
        keys = (sub.get("keys") if isinstance(sub, dict) else None) or {}
        try:
            valid = (webpush.allowed_endpoint(endpoint) and len(webpush.b64url_decode(keys["p256dh"])) == 65
                     and len(webpush.b64url_decode(keys["auth"])) >= 16)
        except Exception:
            valid = False
        if not valid:
            return _error(400, "invalid push subscription")
        device = self._device(request)
        if device is None:
            return _error(401, "This pairing was revoked. Reconnect before registering notifications.")
        if self.store.get_kv(encrypted_push.policy_key(device["id"])) == "1":
            return _error(409, "Repair encrypted push in the current Android app.")
        payload_v = body.get("payload_v")
        if payload_v is not None and (type(payload_v) is not int or payload_v != 1):
            return _error(400, "Unsupported notification payload version")
        self.store.add_push_sub(device["id"], "webpush", endpoint,
                                {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]},
                                 **({"guard_v": 1} if payload_v == 1 else {})})
        return _json({"ok": True})

    async def h_webpush_unsubscribe(self, request: web.Request) -> web.Response:
        device = self._require(request)
        body = await self._body(request)
        removed = self.store.remove_push_sub(endpoint=str(body.get("endpoint") or ""), device_id=device["id"])
        return _json({"ok": True, "removed": removed})

    async def h_encrypted_push_get(self, request: web.Request) -> web.Response:
        device = self._require(request)
        return _json(encrypted_push.status(self.store, device["id"], self._delivered))

    async def h_encrypted_push_put(self, request: web.Request) -> web.Response:
        original = self._require(request)
        signing_key = self.store.device_sign_key(original["id"])
        refused = self._secrets_refused(original)
        if refused is not None:
            return refused
        body = await self._body(request)
        device = self._device(request)
        if device is None or not device.get("verified") or self.store.device_sign_key(device["id"]) != signing_key:
            return _error(403, "Verify this pairing again before configuring encrypted push.")
        try:
            data = self.keys.unseal_json(str(body.get("sealed") or ""), "push-key", device["id"])
            encrypted_push.enroll(self.store, device["id"], data, self.ntfy_server)
        except (keys.SealError, ValueError, TypeError, KeyError):
            return _error(400, "Could not register encrypted push. Use a fresh key and the built-in Google push or this server's configured HTTPS ntfy distributor.")
        self.audit("push.enroll", device, "Encrypted notification key and delivery endpoint registered")
        return _json(encrypted_push.status(self.store, device["id"], self._delivered))

    async def h_encrypted_push_delete(self, request: web.Request) -> web.Response:
        device = self._device(request)
        if device is None or not device.get("verified"):
            return _error(403, "Verify this pairing again before changing encrypted push.")
        encrypted_push.revoke(self.store, device["id"])
        self.audit("push.revoke", device, "Encrypted notification delivery disabled; plaintext fallback remains blocked")
        return _json({"ok": True})

    async def h_ntfy(self, request: web.Request) -> web.Response:
        """Enable ntfy delivery for this device and return the private topic to subscribe to."""
        device = self._require(request)
        if self.store.get_kv(encrypted_push.policy_key(device["id"])) == "1":
            return _error(409, "Encrypted push is required for this pairing. Repair it in the current Winglet app.")
        legacy_shared = self.store.get_kv("ntfy_topic")  # v0.1 gave every phone the same topic
        mine = [sub for sub in self.store.list_push_subs("ntfy")
                if sub["device_id"] == device["id"] and sub["data"].get("topic") != legacy_shared]
        if mine:
            topic = mine[0]["data"]["topic"]
        else:
            # One private topic per phone: unpairing a phone stops exactly its notifications.
            topic = "winglet-" + secrets.token_hex(12)
            if legacy_shared:
                self.store.remove_push_sub(endpoint=f"{self.ntfy_server}/{legacy_shared}", device_id=device["id"])
            self.store.add_push_sub(device["id"], "ntfy", f"{self.ntfy_server}/{topic}",
                                    {"server": self.ntfy_server, "topic": topic})
        return _json({"server": self.ntfy_server, "topic": topic,
                      "subscribe_url": f"{self.ntfy_server}/{topic}"})

    async def _send_ntfy(self, client, data: Dict[str, Any], note: Dict[str, Any]) -> int:
        # ntfy topics transit a third-party server, so only generic text is sent there.
        generic = {"approval": "needs your approval", "question": "has a question for you"}.get(
            note.get("kind", ""), "sent you a message")
        payload = {"topic": data["topic"], "title": self.bot()["title"], "message": f"{self.bot()['title']} {generic}",
                   "tags": ["winglet"], "priority": 4 if note.get("kind") in ("approval", "question") else 3,
                   # Opens the Android app on the same route the web notification uses.
                   "click": f"winglet:/{note.get('url') or '/'}"}
        resp = await client.post(data["server"], json=payload, timeout=15.0)
        return resp.status_code

    async def h_push_test(self, request: web.Request) -> web.Response:
        device = self._require(request)
        # Only to the device asking: testing one phone shouldn't ring every other one.
        result = await self.push_now({"title": self.bot()["title"], "body": "Notifications are working 🎉",
                                      "url": "/", "kind": "test"}, tag="test", device_id=device["id"])
        return _json({"ok": result["accepted"] > 0, **result})

    # -- static web app -----------------------------------------------------------------------

    async def h_static(self, request: web.Request) -> web.StreamResponse:
        tail = request.match_info.get("tail", "")
        if tail.startswith("api/"):
            return _error(404, "not found")
        root = self.web_root
        if root is None or not (root / "index.html").is_file():
            return web.Response(text=_NO_WEB_BUILD, content_type="text/html")
        root = root.resolve()
        candidate = (root / tail).resolve() if tail else root / "index.html"
        inside = candidate == root / "index.html" or root in candidate.parents
        found = inside and candidate.is_file()
        if not found:
            # A missing file (font, script, icon) is a 404, not the HTML shell: a browser handed HTML
            # for a font or script fails in confusing ways, and must not cache that answer.
            if "." in Path(tail).name or tail.startswith(("_expo/", "assets/")):
                return web.Response(status=404, text="not found", headers={"Cache-Control": "no-store"})
            # Client-side routes (/chat/abc) fall back to the SPA shell; Expo also emits <route>.html.
            html = (root / f"{tail}.html").resolve() if tail else None
            candidate = html if html and root in html.parents and html.is_file() else root / "index.html"
        headers = {"Cache-Control": "no-cache"}
        if found and tail.startswith(("_expo/static/", "assets/")):
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        ctype = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if candidate.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        return web.FileResponse(candidate, headers={**headers, "Content-Type": ctype})

    @staticmethod
    async def _body(request: web.Request) -> Dict[str, Any]:
        # body_exists, not can_read_body: a signed request's body has already been read (and cached).
        if not request.body_exists:
            return {}
        try:
            data = await request.json()
        except Exception:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "The request body is not valid JSON."}),
                content_type="application/json") from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "The request body must be a JSON object."}),
                content_type="application/json")
        return data


class _TooLarge(Exception):
    pass


async def _parts(reader):
    while True:
        part = await reader.next()
        if part is None:
            return
        yield part


# Used when the adapter can't read Hermes's own command list.
_DEFAULT_COMMANDS = [
    {"cmd": "/new", "hint": "Start a fresh conversation"},
    {"cmd": "/stop", "hint": "Stop what the agent is doing"},
    {"cmd": "/retry", "hint": "Retry the last reply"},
    {"cmd": "/undo", "hint": "Remove the last exchange"},
    {"cmd": "/model", "hint": "Show or switch the model"},
    {"cmd": "/compress", "hint": "Compress the conversation context"},
    {"cmd": "/usage", "hint": "Token usage for this session"},
    {"cmd": "/help", "hint": "Everything Hermes can do"},
]


def _clean_push_prefs(raw: Any) -> Dict[str, Any]:
    """Validate notification preferences: {muted: {chat_id|"*": until (0 = until turned off)},
    quiet: {start: "HH:MM", end: "HH:MM", utc_offset_min, allow_urgent}}."""
    if not isinstance(raw, dict):
        raise ValueError("expected an object")
    out: Dict[str, Any] = {}
    muted = raw.get("muted") or {}
    if not isinstance(muted, dict) or len(muted) > 200:
        raise ValueError("muted must be an object of chat id to time")
    now = time.time()
    out["muted"] = {str(k)[:64]: float(v) for k, v in muted.items()
                    if isinstance(v, (int, float)) and (v == 0 or v > now)}
    quiet = raw.get("quiet")
    if quiet:
        if not isinstance(quiet, dict):
            raise ValueError("quiet must be an object")
        for key in ("start", "end"):
            if not (isinstance(quiet.get(key), str) and len(quiet[key]) == 5 and quiet[key][2] == ":"
                    and quiet[key][:2].isdigit() and quiet[key][3:].isdigit()
                    and int(quiet[key][:2]) < 24 and int(quiet[key][3:]) < 60):
                raise ValueError("quiet hours need start and end as HH:MM")
        offset = quiet.get("utc_offset_min", 0)
        if not isinstance(offset, (int, float)) or abs(offset) > 14 * 60:
            raise ValueError("utc_offset_min must be minutes from UTC")
        out["quiet"] = {"start": quiet["start"], "end": quiet["end"], "utc_offset_min": int(offset),
                        "allow_urgent": bool(quiet.get("allow_urgent", True))}
    return out


def _push_for(device: Optional[Dict[str, Any]], chat: Optional[Dict[str, Any]], note: Dict[str, Any]) -> bool:
    """Who a notification is for. A member hears about their own chats, except approvals, which only
    owners can answer. Owners hear about their chats, and approvals from anyone's."""
    if device is None:
        return False
    if note.get("kind") == "test" or chat is None:
        return device["role"] == "owner" or note.get("kind") == "test"
    member_chat = chat.get("owner_device")
    if device["role"] == "owner":
        return not member_chat or note.get("kind") == "approval"
    return member_chat == device["id"] and note.get("kind") != "approval"


def _wants_push(prefs: Dict[str, Any], note: Dict[str, Any], now: Optional[float] = None) -> bool:
    """Whether a device's preferences let this notification through. Approvals and questions block the
    agent, so a mute never silences them; quiet hours do unless urgent ones are allowed."""
    if not prefs:
        return True
    now = time.time() if now is None else now
    urgent = note.get("kind") in ("approval", "question")
    if note.get("kind") == "test":
        return True
    muted = prefs.get("muted") or {}
    if not urgent:
        for key in ("*", str(note.get("chat_id") or "")):
            until = muted.get(key)
            if until is not None and (until == 0 or until > now):
                return False
    quiet = prefs.get("quiet")
    if quiet and not (urgent and quiet.get("allow_urgent", True)):
        minute = int((now // 60 + quiet.get("utc_offset_min", 0)) % (24 * 60))
        start = int(quiet["start"][:2]) * 60 + int(quiet["start"][3:])
        end = int(quiet["end"][:2]) * 60 + int(quiet["end"][3:])
        inside = start <= minute < end if start <= end else (minute >= start or minute < end)
        if inside:
            return False
    return True


_NO_WEB_BUILD = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Winglet</title><body style="background:#1e1f22;color:#dbdee1;font:16px system-ui;padding:32px">
<h2>🪽 Winglet is running</h2><p>The web app isn't bundled in this install. Reinstall the plugin from a
release, or use the Android app.</p></body>"""
