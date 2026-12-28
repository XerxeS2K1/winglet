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
