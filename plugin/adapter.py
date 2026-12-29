"""Winglet platform adapter: makes the Winglet app a Hermes messaging platform.

Hermes treats Winglet like Telegram or Discord: each app chat is a gateway chat (its own session),
approvals and clarify questions arrive through the standard adapter hooks, and cron routines can
deliver to the ``home`` chat. The adapter owns a :class:`~.hub.Hub` (HTTP + WebSocket + push) and
translates between the two.

Config (``.env`` or ``config.yaml`` ``platforms.winglet.extra``):
  WINGLET_ENABLED   true to start Winglet with the gateway
  WINGLET_HOST      bind address (default loopback for quick tunnels, 0.0.0.0 for direct access)
  WINGLET_PORT      port (default 8787)
  WINGLET_PUBLIC_URL  the URL your phone uses to reach this server (used in pairing QR codes)
  WINGLET_CONNECTION quick for automatic Cloudflare HTTPS, direct for a custom connection
  WINGLET_NTFY_SERVER ntfy server for Android notifications (default https://ntfy.sh)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Coroutine, Dict, List, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import extra_or_secret, get_scoped_secret, seed_extra_from_env
from gateway.platforms.base import BasePlatformAdapter, ExecApprovalPrompt, SendResult
from gateway.platforms.event import MessageEvent, MessageType

from . import bridge, checkpoints, cli, execution, fallback, hermes_api, local_send, screen, teamwork
from .dependencies import missing_dependencies
from .store import Store

if TYPE_CHECKING:
    from .hub import Hub

logger = logging.getLogger(__name__)

PLATFORM = "winglet"
# Each paired device is its own Hermes user ("winglet:<device id>"). Sessions don't change: Hermes keys a
# DM session by its chat id and leaves the sender out when there is one.
USER_PREFIX = "winglet:"
DEFAULT_PORT = 8787
GENERAL_CHAT_ID = "general"
RECONCILE_SECONDS = 5.0
MAX_MESSAGE_LENGTH = 16_000
_TRUTHY = ("1", "true", "yes", "on")

# -- structured execution activity ------------------------------------------------------------
#
# Hermes fires plugin hooks for every platform and every profile in this process. The tracker below is
# shared by the one Winglet adapter this gateway runs; its resolvers keep only sessions that really
# belong to a Winglet chat, and only that chat's bot.

_TRACKER: Optional[execution.Tracker] = None
_TRACKER_HOOKS: Dict[str, bool] = {}
# Built only when the screen_watch switch is on; None means no observer and no screen routes.
_SCREEN: Optional[screen.ScreenCapture] = None
_ACTIVE: Optional["WingletAdapter"] = None


def _winglet_adapters(runner: Any) -> List["WingletAdapter"]:
    """Every Winglet adapter Hermes has built: the default profile's and one per served bot profile.

    Hermes loads this plugin once per profile, as separate module copies, so module globals are not shared
    between those adapters; the runner is the one thing they all reach."""
    found = []
    maps = [getattr(runner, "adapters", None) or {}]
    maps += list((getattr(runner, "_profile_adapters", None) or {}).values())
    for adapters in maps:
        for platform, adapter in adapters.items():
            if getattr(platform, "value", platform) == PLATFORM:
                found.append(adapter)
    return found



def _resolve_session_chat(session_id: str) -> Optional[Dict[str, Any]]:
    adapter = _ACTIVE
    return adapter._session_chat(session_id) if adapter is not None else None


def _resolve_session_key_chat(session_key: str) -> Optional[str]:
    adapter = _ACTIVE
    return adapter._session_key_chat(session_key) if adapter is not None else None


def _publish_task_event(event: Dict[str, Any]) -> None:
    adapter = _ACTIVE
    if adapter is not None:
        adapter._publish_task_event(event)


PLATFORM_HINT = (
    "You are talking to your owner through Winglet, their personal mobile app. It renders full "
    "Markdown (headings, lists, tables, code blocks, links and images). Keep replies easy to read on "
    "a phone: lead with the answer, use short paragraphs, and avoid very wide tables."
)


def data_dir() -> Path:
    """Per-profile state directory (``<hermes home>/plugin-data/winglet``)."""
    try:
        from plugins.plugin_storage import plugin_data_dir
        return plugin_data_dir("winglet")
    except Exception:
        from hermes_constants import get_hermes_home
        path = get_hermes_home() / "plugin-data" / "winglet"
        path.mkdir(parents=True, exist_ok=True)
        return path


def open_store() -> Store:
    # An in-app update waits for the new version to prove it started. Say so BEFORE the database is first opened (and its
    # schema changed): the rollback puts the database back only if this mark exists. Never blocks a start-up.
    try:
        from . import hermes_api
        from .hub import VERSION
        hermes_api.mark_started(VERSION)
    except Exception:
        logger.debug("[winglet] start mark failed", exc_info=True)
    return Store(data_dir() / "data.db")


def ensure_general_chat(store: Store) -> None:
    """Start-up makes the General chat on a new server, but not again once its owner deleted it: an explicit
    ensure_chat clears the deletion record, so a deleted General came back at the next restart."""
    store.ensure_chat(GENERAL_CHAT_ID, "General", implicit=True)


def profile_info() -> Dict[str, Any]:
    """Name/title/description of the Hermes profile this gateway serves (its Bot Mode identity)."""
    from hermes_constants import get_hermes_home
    home = get_hermes_home()
    name = home.name if home.parent.name == "profiles" else "hermes"
    info = {"name": name, "title": name.replace("-", " ").title() if name != "hermes" else "Hermes",
            "description": ""}
    try:
        from hermes_cli.profiles import read_profile_meta
        meta = read_profile_meta(home)
        info["title"] = meta.get("bot_title") or meta.get("display_name") or info["title"]
        info["description"] = meta.get("description") or ""
    except Exception:
        logger.debug("[winglet] could not read profile metadata", exc_info=True)
    return info


def check_requirements() -> bool:
    return not missing_dependencies()


def validate_config(config) -> bool:
    return True


def is_connected(config) -> bool:
    extra = getattr(config, "extra", {}) or {}
    if extra.get("enabled"):
        return True
    return str(get_scoped_secret("WINGLET_ENABLED", "") or "").strip().lower() in _TRUTHY


def _env_enablement() -> Optional[dict]:
    if str(get_scoped_secret("WINGLET_ENABLED", "") or "").strip().lower() not in _TRUTHY:
        return None
    seed = seed_extra_from_env((
        ("WINGLET_HOST", "host", None),
        ("WINGLET_PORT", "port", int),
        ("WINGLET_PUBLIC_URL", "public_url", lambda v: v.rstrip("/")),
        ("WINGLET_CONNECTION", "connection", None),
        ("WINGLET_NTFY_SERVER", "ntfy_server", lambda v: v.rstrip("/")),
    ), home_env="WINGLET_HOME_CHANNEL", home_default="home")
    return {"enabled": True, **seed}


def _routine_name(job_id: str) -> str:
    try:
        from cron.jobs import get_job
        job = get_job(job_id) or {}
        name = str(job.get("name") or "").strip()
        # Bot Mode names routines "[bot:<name>] <routine>"; the app already shows which bot it is.
        if name.startswith("[bot:") and "]" in name:
            name = name.split("]", 1)[1].strip()
        return name[:100]
    except Exception:
        return ""


# Hermes wraps a routine's result in a header (its name and job id) and a footer about stopping it.
# The app labels the message with the routine's name, so only the result is kept. Hermes's own
# Yuanbao adapter does the same, with the same rule: leave anything that isn't exactly this shape.
_CRON_HEADER = "Cronjob Response: "
_CRON_DIVIDER = "\n-------------\n\n"
_CRON_FOOTER = '\n\nTo stop or manage this job, send me a new message (e.g. "stop reminder '


# Winglet's own chat ids: Updates, the main chat, side chats and members' chats. A routine set to
# deliver to "winglet:home" must reach exactly that chat; without this, Hermes would look "home" up by
# name among known chats and could pick one called "Homelab".
_CHAT_ID = re.compile(r"^(?:home|general|[cm]-[0-9a-f]{8,32})$")


def parse_target_ref(ref: str):
    """A Winglet chat id as written; anything else (a chat's name) goes on to Hermes's lookup."""
    ref = (ref or "").strip()
    return (ref, None) if _CHAT_ID.match(ref) else None


def _unwrap_routine(text: str) -> str:
    if not text.startswith(_CRON_HEADER):
        return text
    divider, footer = text.find(_CRON_DIVIDER), text.rfind(_CRON_FOOTER)
    if divider < 0 or footer <= divider or "\n(job_id: " not in text[:divider]:
        return text
    return text[divider + len(_CRON_DIVIDER):footer].strip() or text


def _strip_cursor(text: str) -> str:
    """Drop the streaming cursor Hermes appends to in-progress previews; the app draws its own."""
    stripped = text.rstrip()
    return stripped[:-1].rstrip() if stripped.endswith("▉") else text


def _strip_skip_hint(question: str) -> str:
    """The text-platform hint ('Reply "skip" to skip…') is noise next to the app's buttons."""
    hints = {'reply "skip" to skip this question.'}
    try:
        from agent.i18n import t
        hints.add(str(t("gateway.clarify.skip_hint")).strip().lower())
    except Exception:
        pass
    lines = [ln for ln in (question or "").splitlines() if ln.strip().lower() not in hints]
    return "\n".join(lines).strip() or question


class WingletAdapter(BasePlatformAdapter):
    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH
    # Always get the closing edit of a streamed reply so the app can mark it complete.
    REQUIRES_EDIT_FINALIZE = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config=config, platform=Platform(PLATFORM))
        extra = config.extra or {}
        self._is_secondary = False  # decided in connect(): Hermes names the profile only after construction
        self._connection = str(extra_or_secret(extra, "connection", "WINGLET_CONNECTION", "direct") or "direct")
        default_host = "127.0.0.1" if self._connection == "quick" else "0.0.0.0"
        self._host = str(extra_or_secret(extra, "host", "WINGLET_HOST", default_host) or default_host)
        try:
            self._port = int(extra_or_secret(extra, "port", "WINGLET_PORT", DEFAULT_PORT) or DEFAULT_PORT)
        except (TypeError, ValueError):
            self._port = DEFAULT_PORT
        self._local_send = local_send.enabled(extra)
        self._ntfy_server = str(extra_or_secret(extra, "ntfy_server", "WINGLET_NTFY_SERVER", "https://ntfy.sh"))
        self._public_url = str(extra_or_secret(extra, "public_url", "WINGLET_PUBLIC_URL", "") or "").rstrip("/")
        self._hub: Optional[Hub] = None
        self._runner = None
        self._tunnel = None
        self._reconcile_task: Optional[asyncio.Task] = None
        self._routine_history_due = 0.0
        self._unwatch_routines = lambda: None
        # (chat_id, status_key) -> message id, so a repeated status edits one line in place.
        self._status_ids: Dict[tuple, str] = {}
        self._fallback_history = fallback.FallbackHistory()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Broadcasts started by hook callbacks; kept referenced until they finish.
        self._execution_tasks: set = set()
        self._title_followers: Dict[str, Any] = {}

    # -- lifecycle -------------------------------------------------------------------------

    def _bot_name_for_secondary(self) -> Optional[str]:
        """The profile Hermes built this adapter for (None for the default profile's adapter)."""
        name = (getattr(self, "_hermes_profile_name", None) or "").strip()
        return None if name in ("", "default") else name

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._is_secondary = self._bot_name_for_secondary() is not None
        if self._is_secondary:
            # A bot's adapter: Hermes built it for that profile. It shares the default adapter's hub, so there is
            # one port, one store and one set of paired devices; it only exists so Hermes stamps its profile.
            primary = next((a for a in _winglet_adapters(getattr(self, "gateway_runner", None))
                            if a is not self and not a._bot_name_for_secondary()), None)
            if primary is None or primary._hub is None:
                logger.warning("[winglet] bot adapter for %s has no running Winglet to attach to", self._hermes_profile_name)
                return False
            self._hub = primary._hub
            self._runner = primary._runner
            self._loop = primary._loop
            self._mark_connected()
            logger.info("[winglet] adapter for bot %s attached to the main Winglet hub", self._bot_name_for_secondary())
            return True
        if not check_requirements():
            logger.warning("[%s] Winglet dependencies unavailable; run hermes winglet setup", self.name)
            return False
        from .hub import Hub

        try:
            store = open_store()
            ensure_general_chat(store)
            # Hermes keeps waiting approvals/questions in memory: after a restart none of the old cards
            # can be answered any more.
            for kind in ("approval", "question"):
                store.expire_pending(kind)
            # Likewise a reply that was mid-stream when the server went down will never be finished.
            store.settle_interrupted_streams()
            hub = Hub(store, web_root=Path(__file__).parent / "web", bot_info=profile_info,
                      ntfy_server=self._ntfy_server, screen=_SCREEN)
            hub.update_home = hermes_api._home()
            from . import fx

            async def _usd_gbp() -> Any:
                return await fx.frankfurter(await hub._client())

            hub.rates = fx.UsdGbp(Path(store.path).parent / "usd-gbp.json", _usd_gbp)
            hub.connection = {"mode": self._connection, "url": None}
            hub.public_url = self._public_url or None
            hub.listen = f"{self._host}:{self._port}"
            hub.on_user_message = self._on_user_message
            hub.on_approval = self._on_approval
            hub.chat_approval_bypass = bridge.chat_approval_bypass(self)
            hub.on_answer = self._on_answer
            hub.hermes_version = hermes_api.hermes_version
            hub.commands_provider = hermes_api.list_commands
            hub.hermes = hermes_api
            if hermes_api.routine_history_available():
                from .routine_history import RoutineHistory
                hub.routine_history = RoutineHistory(Path(store.path).parent / 'routine-history.sqlite')
                self._unwatch_routines = hermes_api.watch_routine_history(lambda: setattr(self, '_routine_history_due', 0.0))
            # Speech-to-text and text-to-speech from this profile's own configuration. The app only sees
            # the capability and provider names; keys and models stay on the server.
            hub.speech = hermes_api.SpeechBackend() if hermes_api.speech_available() else None
            # Hermes's own workspace snapshots, only where this Hermes keeps them.
            hub.checkpoints = (checkpoints.CheckpointService(hermes_api, busy=hub.busy_chats)
                               if hermes_api.checkpoints_available() else None)
            hub.chat_model = self._chat_model
            # Structured task activity is on only when every hook it needs was accepted. Old Hermes
            # versions, or a host that refuses hooks, keep the feature off rather than showing guesses.
            self._loop = asyncio.get_running_loop()
            from . import phone_tools_hermes
            if phone_tools_hermes._REGISTERED:
                from .phone_tools import PhoneTools
                hub.phone_tools = PhoneTools(hub)
            global _ACTIVE
            _ACTIVE = self
            if _TRACKER is not None and _TRACKER_HOOKS and all(_TRACKER_HOOKS.values()):
                _TRACKER.reset()
                hub.execution = _TRACKER
            # The app only offers goals when this Hermes has them (features.goals).
            hub.chat_goal = self._chat_goal if hermes_api.goals_available() else None
            hub.command_resolver = hermes_api.resolve_command
            hub.reload_mcp = self._reload_mcp
            # Other Hermes profiles this gateway serves are more bots on the same server (no new port or pairing).
            hub.bots_provider = self._bots_state if hermes_api.bots_available() else None
            hub.activity_provider = hermes_api.bot_activities
            hub.teamwork_ok = lambda: hermes_api.bots_available() and teamwork.can_deliver()
            if hub.bots_provider is not None:
                loop = asyncio.get_running_loop()
                teamwork.on_bots_changed = lambda: loop.call_soon_threadsafe(hub.bots_changed_soon)
            # Members' tool limits hold only if every turn's final toolsets can be capped (see toolset_limit).
            hub.limits_members = hermes_api.limit_turn_toolsets(self.gateway_runner, PLATFORM) \
                if getattr(self, "gateway_runner", None) is not None else False
            # Conversation branching is installed here and fails closed inside HermesBranchBridge
            # when this Hermes lacks the session-store operations it needs.
            from .branching import BranchService
            hub.branching = BranchService(hub, self)
            from .context_insights import ContextInsights
            hub.context_insights = ContextInsights(hub, self)
            from .processes import Processes
            hub.processes = Processes(self)
            # A private hosted-room worker reuses Hermes's durable scheduler. It
            # owns separate storage and never adopts the user's dashboard rooms.
            from .rooms import Rooms
            from .rooms_hermes import build_worker
            worker = None
            try:
                worker = await asyncio.to_thread(build_worker, self, Path(store.path).parent / "rooms-runtime.sqlite", hub)
                hub.rooms = Rooms(hub, worker, Path(store.path).parent / "rooms-meta.sqlite")
                worker.start()
            except Exception:
                logger.warning("[%s] hosted rooms unavailable on this Hermes", self.name, exc_info=True)
                hub.rooms = None  # the rooms flags in /api/info stay off
                if worker is not None:  # built but not running: release its store handle
                    with contextlib.suppress(Exception):
                        worker.stop(timeout=2)

            from gateway.platforms.shared_ingress import bind_listener
            # No access log: device tokens ride in WebSocket/media query strings and must not reach log files.
            self._runner = await bind_listener(self, hub.build_app(), self._host, self._port, "/api/ws",
                                               access_log=None)
            self._hub = hub
            self._publish_local_send(hub)
            if self._connection == "quick":
                from .tunnel import QuickTunnel, origin_url
                self._tunnel = QuickTunnel(data_dir(), origin_url(self._host, self._port), hub.server_id(),
                                           hub.set_connection, host_header=hub.tunnel_host)
                self._tunnel.start()
                hub.tunnel = self._tunnel
        except OSError as exc:
            logger.error("[%s] could not listen on %s:%s: %s", self.name, self._host, self._port, exc)
            self._set_fatal_error("winglet_bind_failed", f"Port {self._port} is unavailable: {exc}. "
                                  "Set WINGLET_PORT to a free port.", retryable=False)
            return False
        self._reconcile_task = asyncio.ensure_future(self._reconcile_loop())
        self._mark_connected()
        self._wire_plugin_handlers(None)
        logger.info("[%s] Winglet is listening on %s:%s — pair a phone with `hermes winglet pair`",
                    self.name, self._host, self._port)
        return True

    def _publish_local_send(self, hub) -> None:
        """Opt-in: let a script on this machine post into a chat. Always clears any token left by an earlier run."""
        directory = data_dir()
        local_send.withdraw(directory)
        hub.local_send_token = None
        if not self._local_send:
            return
        if self._host not in ("0.0.0.0", "::", "127.0.0.1", "localhost", "::1"):
            logger.warning("[%s] local send needs Winglet to listen on loopback or all addresses; it stays off", self.name)
            return
        try:
            hub.local_send_token = local_send.publish(directory, self._host, self._port)
            logger.info("[%s] local send is on (loopback only)", self.name)
        except OSError:
            logger.warning("[%s] couldn't write the local-send token file; it stays off", self.name)

    async def disconnect(self) -> None:
        self._running = False
        if self._is_secondary:
            self._mark_disconnected()
            self._loop = None
            self._execution_tasks.clear()
            return
        self._unwatch_routines()
        local_send.withdraw(data_dir())
        self._mark_disconnected()
        global _ACTIVE
        if _ACTIVE is self:
            _ACTIVE = None
        if _TRACKER is not None:
            _TRACKER.reset()
        self._loop = None
        self._execution_tasks.clear()
        if self._tunnel is not None:
            await self._tunnel.stop()
            self._tunnel = None
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            try: await self._reconcile_task
            except asyncio.CancelledError: pass
            self._reconcile_task = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._hub is not None:
            await self._hub.aclose()
            if self._hub.routine_history is not None:
                await asyncio.to_thread(self._hub.routine_history.close)
            self._hub.store.close()
            self._hub = None

    # -- inbound -----------------------------------------------------------------------------

    async def _on_user_message(self, chat: Dict[str, Any], text: str, device: Dict[str, Any],
                               message: Dict[str, Any], files: Optional[list] = None,
                               reply: Optional[Dict[str, Any]] = None) -> None:
        source = self.build_source(
            chat_id=chat["id"], chat_name=chat.get("title") or chat["id"], chat_type="dm",
            user_id=USER_PREFIX + device["id"], user_name=device.get("name") or "Phone", message_id=message["id"],
            # The device proved itself with its pairing token before reaching this point.
            role_authorized=True)
        bot = chat.get("bot") or None
        if bot:
            if not self._serves(bot):
                # Hermes would quietly answer as the main bot instead; say what's wrong rather than pretend.
                await self._hub.post_message(chat["id"], "This bot isn't running yet. Hermes starts a new bot by itself "
                                              "within a minute; send your message again then. If it still isn't "
                                              "running, restart the server.", role="system", push=False)
                return
            # Route through the secondary adapter (if any) so Hermes binds the right profile.
            secondary = self._bot_adapter(bot)
            if secondary is not None and secondary is not self:
                await secondary._on_user_message(chat, text, device, message, files=files, reply=reply)
                return
        media_urls, media_types, kinds = [], [], []
        for f in files or []:
            voice = f.get("kind") == "voice"
            try:
                path, media_type, kind = await hermes_api.cache_media(f["path"], f["name"], f["mime"], voice=voice)
            except Exception as exc:
                logger.warning("[%s] could not pass %s to Hermes", self.name, f.get("name"), exc_info=True)
                if self._hub is not None:
                    await self._hub.post_message(
                        chat["id"], "⚠️ An attachment couldn't be prepared, so the message was not sent. "
                        "Try sending it again.", role="system", push=False)
                return
            media_urls.append(path)
            media_types.append(media_type)
            kinds.append("voice" if voice else kind)
        event = MessageEvent(
            text=text, message_type=_message_type(text, kinds),
            source=source, message_id=message["id"], raw_message=message, timestamp=datetime.now(tz=timezone.utc))
        if media_urls:
            event.media_urls = media_urls
            event.media_types = media_types
        if reply:
            # Hermes adds '[Replying to: "…"]' context for the agent, as it does for Telegram replies.
            event.reply_to_message_id = reply["id"]
            event.reply_to_text = reply["text"]
            event.reply_to_is_own_message = reply.get("role") == "bot"
        await self.handle_message(event)

    async def _on_approval(self, item: Dict[str, Any], choice: str) -> bool:
        # Only the exact request this card was shown for; a stale card must never approve a newer one.
        payload = item["payload"]
        return bridge.resolve_approval(payload.get("session_key") or "", payload.get("request_id") or "", choice)

    async def _on_answer(self, item: Dict[str, Any], answer: Any) -> bool:
        payload = item["payload"]
        return bridge.resolve_clarify(payload.get("clarify_id") or "",
                                      bridge.clarify_answer(answer, bool(payload.get("multi_select"))))

    # -- outbound ----------------------------------------------------------------------------

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        hub = self._hub
        if hub is None:
            return SendResult(success=False, error="Winglet is not running", retryable=True)
        metadata = metadata or {}
        text = _strip_cursor(content or "")
        if metadata.get("job_id"):
            # A routine (cron job) delivered its result: keep it in the chat and surface it in the inbox.
            name = _routine_name(str(metadata["job_id"]))
            text = _unwrap_routine(text)
            job_id = str(metadata['job_id'])
            run_id = None
            if getattr(hub, 'routine_history', None) is not None:
                chat = hub.store.get_chat(chat_id)
                bot = (chat or {}).get('bot')
                try:
                    with hub._bot_context(bot):
                        await hub._sync_routine_history(job_id)
                        run_id = hub.routine_history.delivery_run(bot, job_id, text)
                except Exception:
                    logger.debug('Routine delivery history is not available yet', exc_info=True)
            link = {'routine_id': job_id, **({'run_id': run_id} if run_id else {})}
            message = await hub.post_message(chat_id, text, push=False, meta={'routine': name, **link})
            if message is None:
                return SendResult(success=False, error="chat deleted")
            await hub.add_inbox("result", chat_id, f"Routine result: {name}"[:120] if name else "Routine result", text,
                                {"message_id": message["id"], "job_id": job_id, **link})
        elif metadata.get("expect_edits"):
            message = await hub.post_message(chat_id, text, status="streaming")
        else:
            message = await hub.post_message(chat_id, text)
        if message is None:
            return SendResult(success=False, error="chat deleted")
        return SendResult(success=True, message_id=message["id"])

    async def edit_message(self, chat_id: str, message_id: str, content: str, *,
                           finalize: bool = False) -> SendResult:
        hub = self._hub
        if hub is None:
            return SendResult(success=False, error="Winglet is not running")
        current = hub.store.get_message(message_id)
        inbox_id = (current or {}).get("meta", {}).get("inbox_id")
        if inbox_id:
            # Hermes edits an approval card when its request times out: the card is dead from here on.
            await hub.expire_item(inbox_id, _strip_cursor(content or ""))
        message = await hub.edit_message(message_id, _strip_cursor(content or ""), final=finalize)
        return SendResult(success=message is not None, message_id=message_id,
                          error=None if message else "message not found")

    # -- pickers: /model, /reasoning, /fast and command confirmations, as cards in the chat --------

    async def send_model_picker(self, chat_id: str, providers: list, current_model: str, current_provider: str,
                                session_key: str, on_model_selected, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        hub = self._hub
        if hub is None or hub.store.get_chat(str(chat_id)) is None:
            return SendResult(success=False, error="Winglet is not running")
        offered = [{"slug": str(p.get("slug") or ""), "name": str(p.get("name") or p.get("slug") or ""),
                    "models": [str(m) for m in (p.get("models") or [])], "custom_models": True}
                   for p in providers or [] if p.get("slug")]
        # Hermes's chat picker supplies only a preview (currently 50 models). Its shared
        # inventory has the complete cached catalog, including configured custom endpoints.
        try:
            chat = hub.store.get_chat(str(chat_id)) or {}
            with hub._bot_context(chat.get("bot") or None):
                catalog = await asyncio.to_thread(hermes_api.model_options)
            by_slug = {p["slug"]: p for p in offered}
            for p in catalog.get("providers") or []:
                if not p.get("authenticated"):
                    continue
                slug = p["slug"]
                previous = by_slug.get(slug, {})
                by_slug[slug] = {"slug": slug, "name": p.get("name") or slug, "custom_models": True,
                                 "models": list(dict.fromkeys([*(previous.get("models") or []), *(p.get("models") or [])]))}
            offered = list(by_slug.values())
        except Exception:
            logger.debug("[%s] full model inventory unavailable; using Hermes's preview", self.name, exc_info=True)
        if not offered:
            return SendResult(success=False, error="No models")
        message = await hub.post_picker(
            str(chat_id), "model", "Choose a model for this chat",
            {"current_model": current_model or "", "current_provider": current_provider or "",
             "current_label": hermes_api.provider_label(current_provider or ""), "providers": offered},
            on_model_selected)
        return SendResult(success=True, message_id=message["id"] if message else None)

    async def send_choice_picker(self, chat_id: str, title: str, choices: list, session_key: str, on_choice_selected,
                                 metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        hub = self._hub
        if hub is None or hub.store.get_chat(str(chat_id)) is None:
            return SendResult(success=False, error="Winglet is not running")
        options = [{"value": str(c.get("value") or ""), "label": str(c.get("label") or c.get("value") or ""),
                    "current": bool(c.get("is_current"))} for c in choices or [] if c.get("value")]
        if not options:
            return SendResult(success=False, error="No choices")
        message = await hub.post_picker(str(chat_id), "choice", _strip_cursor(title or "Choose"), {"choices": options},
                                        on_choice_selected)
        return SendResult(success=True, message_id=message["id"] if message else None)

    async def send_slash_confirm(self, chat_id: str, title: str, message: str, session_key: str, confirm_id: str,
                                 metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        hub = self._hub
        if hub is None or hub.store.get_chat(str(chat_id)) is None:
            return SendResult(success=False, error="Winglet is not running")

        async def resolve(choice: str) -> str:
            return await hermes_api.resolve_slash_confirm(session_key, confirm_id, choice)

        # Hermes gives up on a confirmation after five minutes; the card expires with it.
        posted = await hub.post_picker(
            str(chat_id), "confirm", _strip_cursor(title or "Confirm"),
            {"detail": _strip_cursor(message or ""), "choices": [
                {"value": "once", "label": "Approve once"}, {"value": "always", "label": "Always approve"},
                {"value": "cancel", "label": "Cancel"}]},
            resolve, ttl=300)
        return SendResult(success=True, message_id=posted["id"] if posted else None)

    async def reauthorize_native_roles(self, source) -> bool:
        """Hermes (0.22.5+) re-checks a role-authorized source with adapter delegation off. A turn from
        this app is allowed while its device is still paired; the app's own internal sender is allowed."""
        user_id = str(getattr(source, "user_id", "") or "")
        if self._hub is None or not user_id.startswith(USER_PREFIX):
            return False
        ident = user_id[len(USER_PREFIX):]
        if ident == "app":
            return True
        try:
            # fresh: this decides whether a turn runs, so a device unpaired a second ago must not pass on a cached row.
            return self._hub.current_device(ident, fresh=True) is not None
        except Exception:
            logger.warning("[%s] couldn't re-check a device's pairing; refusing", self.name, exc_info=True)
            return False

    def toolsets_for_source(self, source) -> Optional[List[str]]:
        """A member's tools, when an owner has limited them, as the list Hermes starts from. Hermes adds
        to it (default-on plugin toolsets, x_search), so toolset_limit caps the result too."""
        user_id = str(getattr(source, "user_id", "") or "")
        if self._hub is None or not user_id.startswith(USER_PREFIX):
            return None
        try:
            return self._hub.member_toolsets(user_id[len(USER_PREFIX):])
        except Exception:
            logger.warning("[%s] couldn't work out a member's tools; giving none this turn", self.name, exc_info=True)
            return list(hermes_api.NO_TOOLS)

    def toolset_limit(self, source) -> Optional[set]:
        """The most a turn from this app may use, after Hermes has resolved it: None for owners and for
        members whose tools aren't limited. Anything that goes wrong means no tools. The gateway asks the
        adapter each source is routed to, so each profile's devices are checked against its own store."""
        platform = getattr(source, "platform", None)
        user_id = str(getattr(source, "user_id", "") or "")
        if getattr(platform, "value", platform) != PLATFORM or not user_id.startswith(USER_PREFIX):
            return None
        hub = self._hub
        if hub is None:
            return set()
        try:
            allowed = hub.member_toolsets(user_id[len(USER_PREFIX):])
        except Exception:
            logger.warning("[%s] couldn't work out a member's tools; giving none this turn", self.name, exc_info=True)
            return set()
        return None if allowed is None else set(allowed) - set(hermes_api.NO_TOOLS)

    async def _reload_mcp(self) -> str:
        """Hermes's /reload-mcp for the bot the request is about, as if sent from its main chat, which also gets
        the note that tools changed. Hermes reloads the servers of the profile the message is routed to."""
        bot = hermes_api.current_bot()
        if bot and not self._serves(bot):
            raise hermes_api.HermesRefused("This bot isn't running yet. Once Hermes has started it, it connects its MCP "
                                           "servers by itself; if it stays offline, restart the server.")
        chat_id = self._hub.home_chat({"role": "owner"}) if bot else GENERAL_CHAT_ID
        owner = self._bot_adapter(bot or "") or self
        source = owner.build_source(chat_id=chat_id, chat_name=chat_id if bot else "General", chat_type="dm",
                                    user_id=USER_PREFIX + "app", user_name="Winglet", role_authorized=True)
        event = MessageEvent(text="/reload-mcp", message_type=MessageType.COMMAND, source=source,
                             timestamp=datetime.now(tz=timezone.utc))
        return await hermes_api.reload_mcp(getattr(self, "gateway_runner", None), event)

    # -- structured execution activity ---------------------------------------------------------

    def _chat_for_entry(self, entry: Any) -> Optional[Dict[str, Any]]:
        """The Winglet chat (and bot) a Hermes session entry belongs to, or None.

        Authority is Hermes's own session record: its origin platform must be Winglet, the chat must
        still exist here, and the profile must be that chat's bot. A session for Telegram, a removed
        bot, a deleted chat or another profile produces no activity in this app.
        """
        hub = self._hub
        if hub is None or entry is None:
            return None
        origin = getattr(entry, "origin", None)
        platform = getattr(origin, "platform", None)
        if str(getattr(platform, "value", platform) or "") != PLATFORM:
            return None
        chat_id = str(getattr(origin, "chat_id", "") or "")
        if not chat_id:
            return None
        chat = hub.store.get_chat(chat_id)
        if chat is None:
            return None
        profile = getattr(origin, "profile", None) or None
        if (chat.get("bot") or None) != profile:
            return None
        return {"chat_id": chat_id, "bot": profile}

    def _session_chat(self, session_id: str) -> Optional[Dict[str, Any]]:
        store = getattr(getattr(self, "gateway_runner", None), "session_store", None)
        if store is None or not session_id:
            return None
        try:
            return self._chat_for_entry(store.lookup_by_session_id(session_id))
        except Exception:
            logger.debug("[%s] could not map a session to a chat", self.name, exc_info=True)
            return None

    def _session_key_chat(self, session_key: str) -> Optional[str]:
        store = getattr(getattr(self, "gateway_runner", None), "session_store", None)
        if store is None or not session_key:
            return None
        try:
            target = self._chat_for_entry(store.lookup_by_session_key(session_key))
        except Exception:
            logger.debug("[%s] could not map a session key to a chat", self.name, exc_info=True)
            return None
        return (target or {}).get("chat_id")

    def _publish_task_event(self, event: Dict[str, Any]) -> None:
        """Send one structured activity event from a hook (possibly a worker thread) to the app."""
        hub, loop = self._hub, self._loop
        if hub is None or loop is None or loop.is_closed():
            return

        def send() -> None:
            try:
                task = asyncio.ensure_future(hub.broadcast(event))
                self._execution_tasks.add(task)
                task.add_done_callback(self._execution_tasks.discard)
            except Exception:
                logger.debug("[%s] task event not delivered", self.name, exc_info=True)

        try:
            loop.call_soon_threadsafe(send)
        except RuntimeError:
            # The loop closed between the check and the hand-off (a restart): nothing to deliver to.
            pass

    # -- chat names: Hermes titles every session itself; Winglet shows that title ---------------------

    async def on_processing_start(self, event: MessageEvent) -> None:
        chat_id = getattr(getattr(event, "source", None), "chat_id", None)
        hub, loop = self._hub, self._loop
        if not chat_id or hub is None or loop is None or not hub.can_auto_title(chat_id):
            return
        if chat_id in self._title_followers:
            return
        task = loop.create_task(self._follow_hermes_title(chat_id))
        self._title_followers[chat_id] = task
        task.add_done_callback(lambda _t, c=chat_id: self._title_followers.pop(c, None))

    async def _follow_hermes_title(self, chat_id: str, *, wait: float = 1.5, patience: float = 45.0,
                                   slow_wait: float = 5.0, ceiling: float = 600.0) -> None:
        """Copy Hermes's title for this chat's session into the chat as it improves.

        Hermes writes a quick title from the first message as the turn starts, then swaps in a better
        one from the model a few seconds later, but a first turn full of tool calls can delay that. So look
        quickly for ``patience`` seconds, then slowly until ``ceiling``. Stop once it is the model's (or the
        user's) title.
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        while self._running and loop.time() < started + ceiling:
            hub = self._hub
            if hub is None or not hub.can_auto_title(chat_id):
                return
            try:
                title, source = await asyncio.to_thread(self._hermes_title, chat_id)
                if title:
                    await hub.auto_title_chat(chat_id, title)
                if title and source not in (None, "derived"):
                    return
            except Exception:
                logger.debug("[%s] could not read Hermes's title for a chat", self.name, exc_info=True)
                return
            await asyncio.sleep(wait if loop.time() < started + patience else slow_wait)

    async def on_processing_complete(self, event: MessageEvent, outcome: Any) -> None:
        """One last look when a turn ends, so a title written after the follower stopped still lands."""
        chat_id = getattr(getattr(event, "source", None), "chat_id", None)
        hub = self._hub
        if not chat_id or hub is None or not hub.can_auto_title(chat_id):
            return
        try:
            title, _source = await asyncio.to_thread(self._hermes_title, chat_id)
            if title:
                await hub.auto_title_chat(chat_id, title)
        except Exception:
            logger.debug("[%s] could not read Hermes's title when a turn ended", self.name, exc_info=True)

    def _hermes_title(self, chat_id: str) -> tuple:
        """(title, source) Hermes holds for this chat's session, or (None, None) when it has none yet."""
        runner = getattr(self, "gateway_runner", None)
        store = getattr(runner, "session_store", None)
        key = self._session_key(chat_id)
        if store is None or not key or not callable(getattr(store, "peek_session_id", None)):
            return None, None
        session_id = store.peek_session_id(key)
        if not session_id:
            return None, None
        title, source = None, None
        # Newer Hermes keeps titles behind a storage interface the session store hands out per session.
        handle_for = getattr(store, "_persistence_for_session_id", None)
        sessions = getattr(handle_for(session_id), "sessions", None) if callable(handle_for) else None
        if sessions is not None and callable(getattr(sessions, "get_title", None)):
            title = sessions.get_title(session_id)
            source_of = getattr(sessions, "get_title_source", None)
            source = source_of(session_id) if callable(source_of) else None
            return title, getattr(source, "value", source)
        # Older Hermes: a session database with the same two reads.
        getter = getattr(store, "_db_for_session_id", None)
        db = getter(session_id) if callable(getter) else getattr(store, "_db", None)
        if db is None or not callable(getattr(db, "get_session_title", None)):
            return None, None
        title = db.get_session_title(session_id)
        source_of = getattr(db, "get_session_title_source", None)
        return title, getattr(source_of(session_id), "value", source_of(session_id)) if callable(source_of) else None

    def _session_key(self, chat_id: str) -> Optional[str]:
        """The key Hermes files this chat's session under, or None outside a gateway."""
        runner = getattr(self, "gateway_runner", None)
        if runner is None:
            return None
        # A bot's chat is keyed through that bot's own adapter: Hermes stamps its profile on the source, so the key
        # carries the profile's namespace (stop, approvals and steering find the right session).
        owner = self._bot_adapter(self._bot_of(chat_id) or "") or self
        source = owner.build_source(chat_id=chat_id, chat_name=chat_id, chat_type="dm", user_id=USER_PREFIX + "app",
                                    user_name="Winglet", role_authorized=True)
        # The runner's own key (it adds the profile's namespace); a DM key leaves the sender out.
        key_for = getattr(runner, "_session_key_for_source", None)
        if key_for is None:
            from gateway.session import build_session_key as key_for
        return key_for(source)

    # -- bots: other profiles this gateway serves --------------------------------------------------

    def _bot_of(self, chat_id: str) -> Optional[str]:
        chat = self._hub.store.get_chat(chat_id) if self._hub is not None else None
        return (chat or {}).get("bot") or None

    def _serves(self, bot: str) -> bool:
        """A bot is served when Hermes has built (and connected) a Winglet adapter for its profile.

        That adapter is what makes Hermes bind the turn to the bot's profile; with none, a message would
        quietly be answered by the main bot, so the chat says so instead."""
        return self._bot_adapter(bot) is not None

    def _bot_adapter(self, bot: str) -> Optional["WingletAdapter"]:
        """The adapter Hermes built for this bot's profile, once it is connected to the hub (else None)."""
        if not bot:
            return None
        for adapter in _winglet_adapters(getattr(self, "gateway_runner", None)):
            if adapter._bot_name_for_secondary() == bot and getattr(adapter, "_hub", None) is not None:
                return adapter
        return None

    def _bots_state(self) -> Dict[str, Any]:
        state = hermes_api.multiplex_state(getattr(self, "gateway_runner", None))
        bots = [{**b, "served": self._serves(b["name"])} for b in hermes_api.list_bots()]
        return {"bots": bots, "multiplex": state["multiplex"], "reason": state["reason"]}

    def _chat_model(self, chat_id: str) -> Optional[Dict[str, Any]]:
        try:
            key = self._session_key(chat_id)
            found = hermes_api.chat_model(self.gateway_runner, key) if key else None
            # Status notes arrive at the profile adapter; the shared hub reads through the primary one.
            bot_of, bot_adapter = getattr(self, "_bot_of", None), getattr(self, "_bot_adapter", None)
            owner = (bot_adapter(bot_of(chat_id) or "") if callable(bot_of) and callable(bot_adapter) else None) or self
            if key:
                found = fallback.history_for(owner).read(self.gateway_runner, key, found)
            return found
        except Exception:
            logger.debug("[%s] chat model unavailable", self.name, exc_info=True)
            return None

    def _chat_goal(self, chat_id: str) -> Optional[Dict[str, Any]]:
        try:
            key = self._session_key(chat_id)
            return hermes_api.chat_goal(self.gateway_runner, key) if key else None
        except Exception:
            logger.debug("[%s] chat goal unavailable", self.name, exc_info=True)
            return None

    async def send_or_update_status(self, chat_id: str, status_key: str, content: str, *,
                                    metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        """Hermes's lifecycle and status notes (context pressure, compression, fallback): one line per
        kind, edited in place instead of a new bubble each time."""
        hub = self._hub
        if hub is None:
            return SendResult(success=False, error="Winglet is not running")
        text = _strip_cursor(content or "")
        try:
            fallback.history_for(self).notice(self.gateway_runner, self._session_key(chat_id), text)
        except Exception:
            logger.debug("[%s] fallback notice context unavailable", self.name, exc_info=True)
        key = (str(chat_id), str(status_key))
        cached = self._status_ids.get(key)
        if cached and hub.store.get_message(cached) is not None:
            message = await hub.edit_message(cached, text, final=True)
            if message is not None:
                return SendResult(success=True, message_id=cached)
        message = await hub.post_message(chat_id, text, role="system", meta={"status_key": str(status_key)}, push=False)
        if message is not None:
            self._status_ids[key] = message["id"]
        return SendResult(success=True, message_id=message["id"] if message else None)

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        return bool(self._hub and await self._hub.delete_message(message_id))

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        if self._hub is not None:
            await self._hub.set_typing(chat_id, True)

    async def stop_typing(self, chat_id: str) -> None:
        if self._hub is not None:
            await self._hub.set_typing(chat_id, False)

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        chat = self._hub.store.get_chat(chat_id) if self._hub else None
        return {"name": (chat or {}).get("title") or chat_id, "type": "dm", "chat_id": chat_id}

    # -- approvals & questions ------------------------------------------------------------------

    def send_exec_approval(
        self, chat_id: str, command: str, session_key: str, description: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None, allow_permanent: bool = True, allow_session: bool = True,
        smart_denied: bool = False, *, request_id: Optional[str] = None, audience: str = "",
    ) -> Coroutine[Any, Any, SendResult]:
        """Capture the notified ID synchronously, then let Hermes render/schedule its prompt.

        An async override would run after the notifier's frame has disappeared. This regular
        function returns the usual awaitable, with only the immutable ID copied across threads.
        Explicit identity takes precedence; stale/invalid supplied IDs never trigger inference.
        """
        metadata = dict(metadata or {})
        if request_id is not None:
            metadata["approval_request_id"] = request_id
        elif "approval_request_id" not in metadata:
            identity = bridge.notified_request_id(self, chat_id, session_key)
            if identity is not None:
                metadata["approval_request_id"] = identity
        # Hermes 1.1 names who may answer a request raised in a shared chat or room with ``audience``. Pass it on only
        # when there is one: a Hermes before 1.1 neither sends it nor accepts it.
        return super().send_exec_approval(
            chat_id=chat_id, command=command, session_key=session_key, description=description,
            metadata=metadata, allow_permanent=allow_permanent, allow_session=allow_session,
            smart_denied=smart_denied, **({"audience": audience} if audience else {}))

    async def _send_exec_approval_prompt(self, prompt: ExecApprovalPrompt) -> SendResult:
        hub = self._hub
        if hub is None:
            return SendResult(success=False, error="Winglet is not running")
        labels = {choice: label for label, choice, _style in prompt.actions}
        styles = {choice: style for _label, choice, style in prompt.actions}
        claimed = {i["payload"].get("request_id") for i in hub.store.pending_items("approval")
                   if i["payload"].get("session_key") == prompt.session_key}
        # The ID must travel with the prompt, not be guessed from today's queue. The namespaced
        # metadata field is an integration contract for Hermes versions forwarding approval identity;
        # a native request_id on the prompt also supports versions adding it to ExecApprovalPrompt.
        identity = getattr(prompt, "request_id", None) or (prompt.metadata or {}).get("approval_request_id")
        request_id = bridge.pick_request_id(bridge.queued_approvals(prompt.session_key) or [], identity,
                                            {r for r in claimed if r})
        if request_id is None:
            logger.warning("[%s] approval identity unavailable; using Hermes' text approval flow",
                           self.name)
            # The gateway falls back to its /approve instructions when button delivery is unsupported.
            # Do not persist or push a card whose identity is unknown or already expired.
            return SendResult(success=False, error="An active approval request ID is required for buttons")
        item = await hub.add_inbox(
            "approval", prompt.chat_id, "Approval needed", prompt.command,
            {"command": prompt.command, "description": prompt.description,
             "choices": [c for c in prompt.choices if c in ("once", "deny")] if prompt.smart_denied else prompt.choices,
             "labels": labels, "styles": styles, "session_key": prompt.session_key,
             "request_id": request_id, "smart_denied": prompt.smart_denied})
        if item is None:
            return SendResult(success=False, error="chat deleted")
        message = await hub.post_message(prompt.chat_id, prompt.description or "Approval needed", role="system",
                                         meta={"inbox_id": item["id"], "kind": "approval"}, push=False)
        if message is None:
            return SendResult(success=False, error="chat deleted")
        return SendResult(success=True, message_id=message["id"])

    async def send_clarify(self, chat_id: str, question: str, choices: Optional[list], clarify_id: str,
                           session_key: str, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        hub = self._hub
        if hub is None:
            return SendResult(success=False, error="Winglet is not running")
        multi = False
        try:
            from tools import clarify_gateway as _cg
            with _cg._lock:
                multi = bool(getattr(_cg._entries.get(clarify_id), "multi_select", False))
        except Exception:
            pass
        question = _strip_skip_hint(question)
        item = await hub.add_inbox(
            "question", chat_id, "Question", question,
            {"question": question, "choices": [str(c) for c in (choices or [])], "clarify_id": clarify_id,
             "session_key": session_key, "multi_select": multi})
        if item is None:
            return SendResult(success=False, error="chat deleted")
        message = await hub.post_message(chat_id, question, role="system",
                                         meta={"inbox_id": item["id"], "kind": "question"}, push=False)
        if message is None:
            return SendResult(success=False, error="chat deleted")
        return SendResult(success=True, message_id=message["id"])

    async def retire_clarify_card(self, clarify_id: str, notice: Optional[str] = None) -> None:
        hub = self._hub
        if hub is None:
            return
        for item in hub.store.pending_items("question"):
            if item["payload"].get("clarify_id") == clarify_id:
                await hub.expire_item(item["id"], notice or "")

    async def _reconcile_loop(self) -> None:
        """Expire cards whose request ended elsewhere (timeout, /stop, answered in another client)."""
        while True:
            await asyncio.sleep(RECONCILE_SECONDS)
            try:
                await self._reconcile_once()
                import time
                hub = self._hub
                if hub is not None and hub.routine_history is not None and time.monotonic() >= self._routine_history_due:
                    self._routine_history_due = time.monotonic() + 30
                    for bot in [None] + [b['name'] for b in hub.bots() if b.get('served', True)]:
                        try:
                            with hub._bot_context(bot):
                                for event in await hub._sync_routine_history():
                                    await hub.broadcast({**event, 'bot': bot})
                        except asyncio.CancelledError: raise
                        except Exception: logger.debug('Routine history observation failed for a served profile', exc_info=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("[%s] inbox reconcile failed", self.name, exc_info=True)

    async def _reconcile_once(self) -> None:
        hub = self._hub
        if hub is None:
            return
        for item in hub.store.pending_items():
            payload = item["payload"]
            if item["kind"] == "approval":
                queued = bridge.queued_approvals(payload.get("session_key") or "")
                if queued is not None and payload.get("request_id") not in {e.get("request_id") for e in queued}:
                    await hub.expire_item(item["id"])
            elif item["kind"] == "question" and bridge.clarify_pending(payload.get("clarify_id") or "") is False:
                await hub.expire_item(item["id"])

    # -- media ------------------------------------------------------------------------------------

    async def _send_attachment(self, chat_id: str, path: str, caption: Optional[str],
                               name: Optional[str] = None) -> SendResult:
        hub = self._hub
        if hub is None:
            return SendResult(success=False, error="Winglet is not running")
        try:
            # Off the event loop: an agent's video can be hundreds of MB.
            attachment = await asyncio.to_thread(hub.add_media, path, name)
        except OSError as exc:
            return SendResult(success=False, error=f"could not read {path}: {exc}")
        message = await hub.post_message(chat_id, caption or "", meta={"attachments": [attachment]})
        return SendResult(success=True, message_id=message["id"] if message else None)

    async def send_image(self, chat_id: str, image_url: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        text = f"![image]({image_url})" + (f"\n\n{caption}" if caption else "")
        return await self.send(chat_id, text, reply_to=reply_to, metadata=metadata)

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None,
                              reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
                              **kwargs) -> SendResult:
        return await self._send_attachment(chat_id, image_path, caption)

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None,
                            file_name: Optional[str] = None, reply_to: Optional[str] = None,
                            metadata: Optional[Dict[str, Any]] = None, **kwargs) -> SendResult:
        return await self._send_attachment(chat_id, file_path, caption, file_name)

    async def send_voice(self, chat_id: str, audio_path: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
                         **kwargs) -> SendResult:
        return await self._send_attachment(chat_id, audio_path, caption)

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
                         **kwargs) -> SendResult:
        return await self._send_attachment(chat_id, video_path, caption)


def _message_type(text: str, kinds: list):
    """Voice beats documents beats photos, as other platforms do (a document turns on Hermes's
    document handling; a voice note turns on transcription)."""
    for kind, name in (("voice", "VOICE"), ("document", "DOCUMENT"), ("image", "PHOTO"), ("video", "VIDEO"),
                       ("audio", "AUDIO")):
        if kind in kinds:
            return getattr(MessageType, name)
    return MessageType.COMMAND if text.startswith("/") else MessageType.TEXT


def register(ctx) -> None:
    global _TRACKER, _TRACKER_HOOKS, _SCREEN
    if _TRACKER is None:
        _TRACKER = execution.Tracker(_resolve_session_chat, publish=_publish_task_event,
                                     resolve_key=_resolve_session_key_chat)
        if _SCREEN is None and screen.screen_watch_enabled():
            _SCREEN = screen.ScreenCapture()
        _TRACKER_HOOKS = execution.register_hooks(ctx, _TRACKER, screen=_SCREEN)
    platform = dict(
        name=PLATFORM, label="Winglet", adapter_factory=lambda cfg: WingletAdapter(cfg),
        check_fn=check_requirements, validate_config=validate_config, is_connected=is_connected,
        required_env=[], install_hint="hermes winglet setup",
        env_enablement_fn=_env_enablement, cron_deliver_env_var="WINGLET_HOME_CHANNEL",
        max_message_length=MAX_MESSAGE_LENGTH, emoji="🪽", pii_safe=True, allow_update_command=True,
        platform_hint=PLATFORM_HINT)
    # Newer Hermes accepts these; an older one raises TypeError, so try fewer until one is accepted.
    for extras in ({"parse_target_ref_fn": parse_target_ref, "standalone_sender_fn": local_send.standalone_sender},
                   {"parse_target_ref_fn": parse_target_ref}, {}):
        try:
            ctx.register_platform(**platform, **extras)
            break
        except TypeError:
            continue
    ctx.register_cli_command(
        name="winglet", help="Pair phones and manage the Winglet app",
        setup_fn=cli.setup_parser, handler_fn=cli.main,
        description="Winglet: your Hermes agents on your phone. Start with `hermes winglet setup`.")
    # Bots ask each other, and make new ones with an owner's approval.
    teamwork.register(ctx)
    from .phone_tools_hermes import register as register_phone_tools
    register_phone_tools(ctx)
