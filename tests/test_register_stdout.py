"""Registering the plugin must not load Hermes's JSON-RPC server module.

``tui_gateway.server`` does ``sys.stdout = sys.stderr`` when it is imported (stdout is its JSON-RPC pipe). Importing
it from ``register()`` (through ``bots_available()``) therefore silently swapped stdout for whatever process was
loading plugins; Hermes's own ``plugins validate`` capability probe reads its answer from stdout and failed.
A stand-in server module with the same import side effect is used, so this runs on every Hermes version.
"""
import io
import sys
import textwrap
from types import ModuleType, SimpleNamespace

import pytest

from plugin import hermes_api, teamwork


@pytest.fixture
def swapping_server(tmp_path, monkeypatch):
    package = tmp_path / 'fake_hermes' / 'tui_gateway'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('')
    (package / 'server.py').write_text(textwrap.dedent('''
        import sys
        sys.stdout = sys.stderr          # what Hermes's server module does when it is imported
        _methods = {"profiles.create": object()}
    '''))
    monkeypatch.syspath_prepend(str(package.parent))
    for name in [n for n in sys.modules if n == 'tui_gateway' or n.startswith('tui_gateway.')]:
        monkeypatch.delitem(sys.modules, name)
    profiles = ModuleType('hermes_cli.profiles')
    profiles.profiles_to_serve = profiles.read_profile_meta = lambda *a, **k: {}
    monkeypatch.setitem(sys.modules, 'hermes_cli.profiles', profiles)
    if 'hermes_cli' not in sys.modules:
        monkeypatch.setitem(sys.modules, 'hermes_cli', ModuleType('hermes_cli'))
    monkeypatch.setattr(teamwork, 'can_deliver', lambda: True)
    yield monkeypatch
    for name in [n for n in sys.modules if n == 'tui_gateway' or n.startswith('tui_gateway.')]:
        del sys.modules[name]   # the stand-in must not leak into other tests (monkeypatch then puts the real ones back)


def test_register_does_not_import_the_server_module_or_touch_stdout(swapping_server):
    marker = io.StringIO()
    swapping_server.setattr(sys, 'stdout', marker)   # set inside the test: pytest's capture re-points it between phases
    ctx = SimpleNamespace(register_tool=lambda **kw: None, register_hook=lambda *a, **k: None)
    teamwork.register(ctx)
    assert 'tui_gateway.server' not in sys.modules
    assert sys.stdout is marker


def test_asking_whether_bots_exist_leaves_stdout_as_it_found_it(swapping_server):
    marker = io.StringIO()
    swapping_server.setattr(sys, 'stdout', marker)
    assert hermes_api.bots_available() is True   # the server's method table was still consulted
    assert 'tui_gateway.server' in sys.modules
    assert sys.stdout is marker
