"""The config mutation lock moved between Hermes releases; Winglet must find it in either place."""
import sys
import threading
import types

import pytest

from plugin import advanced_config as ac


def _fake(monkeypatch, name, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


@pytest.fixture
def hermes_config_modules(monkeypatch):
    """Hermes config modules with the required functions; each test adds the lock where it wants it."""
    names = ("get_config_path", "require_readable_config_before_write", "load_config",
             "atomic_config_replace", "validate_config_structure")
    pkg = _fake(monkeypatch, "hermes_cli")
    pkg.__path__ = []
    config = _fake(monkeypatch, "hermes_cli.config", **{n: (lambda *a, **k: None) for n in names})
    _fake(monkeypatch, "hermes_cli.web_server_config", CONFIG_SCHEMA={"x": 1})
    routers = _fake(monkeypatch, "hermes_cli.web_routers")
    routers.__path__ = []
    return config


def test_the_lock_is_found_where_hermes_1_1_keeps_it(hermes_config_modules, monkeypatch):
    lock = threading.RLock()
    _fake(monkeypatch, "hermes_cli.config_backend", CONFIG_MUTATION_LOCK=lock)
    _fake(monkeypatch, "hermes_cli.web_routers._common")  # v1.1: the old private name is gone
    assert ac.dependencies()[2] is lock
    assert ac.available() is True


def test_the_lock_is_found_where_older_hermes_keeps_it(hermes_config_modules, monkeypatch):
    lock = threading.RLock()
    monkeypatch.delitem(sys.modules, "hermes_cli.config_backend", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.config_backend", None)  # import fails
    _fake(monkeypatch, "hermes_cli.web_routers._common", _CONFIG_MUTATION_LOCK=lock)
    assert ac.dependencies()[2] is lock
    assert ac.available() is True


def test_editing_is_reported_unavailable_only_when_the_lock_is_in_neither_place(hermes_config_modules, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.config_backend", None)
    _fake(monkeypatch, "hermes_cli.web_routers._common")
    assert ac.available() is False


def test_set_default_model_uses_the_same_lock_lookup(hermes_config_modules, monkeypatch):
    from plugin import hermes_api
    lock = threading.RLock()
    _fake(monkeypatch, "hermes_cli.config_backend", CONFIG_MUTATION_LOCK=lock)
    _fake(monkeypatch, "hermes_cli.web_routers._common")
    seen = {}
    _fake(monkeypatch, "hermes_cli.web_server_config",
          _prepare_main_assignment=lambda *a: "prepared",
          _apply_model_assignment_sync=lambda *a, **k: seen.setdefault("held", lock._is_owned()) and
          {"provider": "p", "model": "m"} or {"provider": "p", "model": "m"})
    config = sys.modules["hermes_cli.config"]
    config.load_config = lambda: {}
    result = hermes_api.set_default_model.__wrapped__("p", "m", confirm=True)
    assert result == {"ok": True, "provider": "p", "model": "m"}
    assert seen["held"] is True
