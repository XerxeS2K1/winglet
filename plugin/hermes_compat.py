"""Where Hermes keeps things, release by release.

Hermes moves modules between releases. Each helper here prefers the newest location and falls back
to the older one, and raises ImportError only when both are missing, so a feature reports itself
unavailable instead of crashing on an older or newer Hermes. Imports are inside the functions:
this file must import cleanly with no Hermes installed.
"""

import contextlib
from pathlib import Path


def config_mutation_lock():
    """The lock Hermes holds while it edits config.yaml (an RLock)."""
    try:
        from hermes_cli.config_backend import CONFIG_MUTATION_LOCK  # Hermes 1.1
        return CONFIG_MUTATION_LOCK
    except ImportError:
        from hermes_cli.web_routers._common import _CONFIG_MUTATION_LOCK  # before 1.1
        return _CONFIG_MUTATION_LOCK


def dashboard_oauth():
    """(DashboardOAuthFlow, exception_message) for an MCP server sign-in."""
    try:
        from tools.mcp.auth.flows import DashboardOAuthFlow, exception_message  # Hermes 1.1
    except ImportError:
        from tools.mcp_dashboard_oauth import DashboardOAuthFlow, exception_message  # before 1.1
    return DashboardOAuthFlow, exception_message


def transcribe_recording():
    """Hermes's "transcribe one recording" function."""
    try:
        from speech.voice.mode import transcribe_recording  # Hermes 1.1
    except ImportError:
        from tools.voice_mode import transcribe_recording  # before 1.1
    return transcribe_recording


def stt_provider_functions():
    """(provider-name function, config loader) for speech-to-text."""
    try:
        from speech.transcription.transcriber import _get_provider, _load_stt_config  # Hermes 1.1
    except ImportError:
        from tools.transcription_tools import _get_provider, _load_stt_config  # before 1.1
    return _get_provider, _load_stt_config


class _StoreReader:
    """Read-only session verbs over Hermes's storage interface (v1.1 and later)."""

    def __init__(self, store, window):
        self._store, self._window = store, window

    def list_cron_job_runs(self, job_id, limit=20, offset=0):
        runs = self._store.sessions.list_cron_job_runs(str(job_id), self._window(limit=limit, offset=offset))
        return [run.as_cron_row() for run in runs]


def session_row(db, session_id):
    """One session as the plain row dict (``source``, ``hidden``, ...), or None. ``db`` is what Hermes hands out:
    a SessionDB before 1.1 (``get_session``), a Persistence handle from 1.1 (``sessions.get``)."""
    if hasattr(db, "get_session"):  # before 1.1; Persistence refuses unknown names with AttributeError
        return db.get_session(session_id)
    record = db.sessions.get(session_id)
    return None if record is None else record.as_session_row()


def sessions_available() -> bool:
    """Whether some way of reading session records exists: the storage interface, else SessionDB."""
    try:
        from persistence_assembly import open_persistence_reader  # noqa: F401
        from persistence.conversation.sessions import SessionWindow  # noqa: F401
        return True
    except ImportError:
        pass
    try:
        from hermes_state import SessionDB  # before 1.1
        return callable(getattr(SessionDB, "list_cron_job_runs", None))
    except Exception:
        return False


@contextlib.contextmanager
def session_reader(home):
    """A read-only view of the session records in the profile at ``home``; never creates the store.

    Yields an object with ``list_cron_job_runs(job_id, limit, offset)`` returning plain dicts with
    ``id``, ``started_at``, ``ended_at`` and ``source``.
    """
    path = Path(home) / "state.db"
    try:
        from persistence_assembly import open_persistence_reader
        from persistence.conversation.sessions import SessionWindow
    except ImportError:
        from hermes_state import SessionDB  # before 1.1
        db = SessionDB(db_path=path, read_only=True)
        try:
            yield db
        finally:
            db.close()
        return
    with open_persistence_reader(path) as store:
        yield _StoreReader(store, SessionWindow)


def process_registry_module():
    """The module holding Hermes's background-process registry."""
    try:
        import terminal_backends.process_registry as module  # Hermes 1.1
    except ImportError:
        import tools.process_registry as module  # before 1.1
    return module


def process_checkpoint_path():
    """Where Hermes writes its crash-recovery list of background processes for the active profile."""
    module = process_registry_module()
    path = getattr(module, "_checkpoint_path", None)  # Hermes 1.1: resolved per call, per profile
    return path() if callable(path) else module.CHECKPOINT_PATH  # before 1.1: one module constant


def session_parent(store, key, session_id):
    """The parent session id of ``session_id``, from a gateway session store; None when there is none or unknown."""
    handle = getattr(store, "_persistence_for_key", None)
    if callable(handle):  # Hermes 1.1: the storage interface
        persistence = handle(key)
        record = persistence.sessions.get(session_id) if persistence is not None else None
        return getattr(record, "parent_session_id", None)
    getter = getattr(store, "_db_for_key", None)  # before 1.1: the session database
    db = getter(key) if callable(getter) else None
    return ((db.get_session(session_id) if db is not None else None) or {}).get("parent_session_id")


def session_store_can_trace_parents(store) -> bool:
    return any(callable(getattr(store, name, None)) for name in ("_persistence_for_key", "_db_for_key"))


def async_delegations():
    """(list function, live states) for Hermes's background delegations."""
    try:
        from agent.subagents.background import list_async_delegations, _LIVE_STATES  # Hermes 1.1
    except ImportError:
        from tools.async_delegation import list_async_delegations, _LIVE_STATES  # before 1.1
    return list_async_delegations, _LIVE_STATES


def is_interrupted():
    """Hermes's "has /stop been pressed for this tool call" function."""
    try:
        from tools.context import is_interrupted  # Hermes 1.1
    except ImportError:
        from tools.interrupt import is_interrupted  # before 1.1
    return is_interrupted
