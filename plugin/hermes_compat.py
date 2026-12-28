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
