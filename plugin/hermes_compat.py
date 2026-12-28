"""Where Hermes keeps things, release by release.

Hermes moves modules between releases. Each helper here prefers the newest location and falls back
to the older one, and raises ImportError only when both are missing, so a feature reports itself
unavailable instead of crashing on an older or newer Hermes. Imports are inside the functions:
this file must import cleanly with no Hermes installed.
"""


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
