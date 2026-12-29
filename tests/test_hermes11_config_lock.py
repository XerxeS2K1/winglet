"""Hermes v1.1 config editing: the lock Winglet holds is the one Hermes itself writes config.yaml under.

Hermes v1.1 renamed ``hermes_cli.web_routers._common._CONFIG_MUTATION_LOCK`` to
``hermes_cli.config_backend.CONFIG_MUTATION_LOCK``. These tests use the installed Hermes, not stand-ins;
they skip when no Hermes is importable. The stand-in layouts are in test_hermes_compat_lock.py.
"""
import re
from pathlib import Path

import pytest

from plugin import advanced_config as ac
from plugin import hermes_api, hermes_compat
from plugin.hub import Hub
from plugin.store import Store

config = pytest.importorskip("hermes_cli.config")
pytest.importorskip("hermes_cli.web_server_config")

PLUGIN = Path(__file__).resolve().parent.parent / "plugin"


def installed_lock():
    """The lock the installed Hermes's own config writer holds, found the way Hermes names it."""
    try:
        from hermes_cli import config_backend
        return config_backend.CONFIG_MUTATION_LOCK
    except ImportError:
        from hermes_cli.web_routers import _common
        return _common._CONFIG_MUTATION_LOCK


def test_winglet_finds_the_lock_the_installed_hermes_uses():
    assert hermes_compat.config_mutation_lock() is installed_lock()
    assert ac.dependencies()[2] is installed_lock()


def test_the_removed_private_name_is_imported_nowhere_but_the_fallback():
    offenders = []
    for path in sorted(PLUGIN.glob("*.py")):
        if path.name == "hermes_compat.py":
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"from\s+hermes_cli\.web_routers\._common\s+import[^#\n]*\b_CONFIG_MUTATION_LOCK", line):
                offenders.append(f"{path.name}:{number}")
    assert offenders == []


class SpyLock:
    """Wraps the real lock and counts how often it is entered."""

    def __init__(self, real):
        self.real, self.entered = real, 0

    def __enter__(self):
        self.entered += 1
        return self.real.__enter__()

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)


def test_an_edit_made_through_winglet_is_written_under_hermes_lock(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    try:
        from hermes_cli import config_backend as holder
        name = "CONFIG_MUTATION_LOCK"
    except ImportError:
        from hermes_cli.web_routers import _common as holder
        name = "_CONFIG_MUTATION_LOCK"
    spy = SpyLock(getattr(holder, name))
    monkeypatch.setattr(holder, name, spy)
    token = set_hermes_home_override(str(tmp_path))
    try:
        (tmp_path / "config.yaml").write_text("agent:\n  max_turns: 30\n")
        before = ac.operate()
        assert spy.entered == 1
        ac.operate({"revision": before["revision"], "changes": {"agent.max_turns": 41}}, apply=True)
        assert spy.entered == 2
        assert config.load_config()["agent"]["max_turns"] == 41
    finally:
        reset_hermes_home_override(token)


@pytest.fixture
def hub(tmp_path):
    store = Store(tmp_path / "data.db")
    yield Hub(store)
    store.close()


def test_config_flags_follow_whether_the_installed_hermes_has_the_lock(hub, monkeypatch):
    hub.hermes = hermes_api
    keys = ("config_catalog", "config_validate", "config_edit")
    assert [hub.features()[k] for k in keys] == [True, True, True]

    def gone():
        raise ImportError("no lock in this Hermes")
    monkeypatch.setattr(hermes_compat, "config_mutation_lock", gone)
    assert [hub.features()[k] for k in keys] == [False, False, False]
    hub.hermes = None
    assert [hub.features()[k] for k in keys] == [False, False, False]
