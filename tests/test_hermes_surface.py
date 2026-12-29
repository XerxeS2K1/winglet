"""Every Hermes name the plugin imports still exists in the installed Hermes.

Hermes is not a stable API: it renamed or removed things between releases (`local_delivery_command` went away and
ask_bot vanished without an error). The plugin imports many Hermes names inside functions, so a missing one only
shows when that feature is used. This reads the plugin's imports and Hermes's source (without importing
Hermes) and fails on the first release that no longer has one, naming it. Where the plugin guards an import
(`try: ... except ImportError`), the feature switches itself off, so those are listed separately, not failed.

Runs only where Hermes is installed (CI has a job for it, and the weekly job runs it against Hermes main).
"""

import ast
import importlib.util
import re
import sys
from pathlib import Path

import pytest

HERMES_TOP = ("gateway", "tools", "hermes_cli", "agent", "hermes_state", "hermes_constants", "tui_gateway",
              "hermes_state_runtime", "run_agent", "cron", "hermes_time", "model_tools", "bots", "approval",
              "terminal_backends", "persistence_assembly", "persistence")
PLUGIN = Path(__file__).resolve().parent.parent / "plugin"

spec = importlib.util.find_spec("hermes_cli")
pytestmark = pytest.mark.skipif(spec is None or not spec.submodule_search_locations, reason="needs Hermes Agent installed")


def _root() -> Path:
    return Path(list(spec.submodule_search_locations)[0]).parent


def _module_file(root: Path, module: str):
    base = root.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.exists():
            return candidate
    return None


def _defined(path: Path) -> set:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8", errors="replace"))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names


def _guarded(tree) -> set:
    """Ids of import nodes inside a `try` whose handlers catch ImportError/Exception: Winglet copes if they fail."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(
                h.type is None or "ImportError" in ast.dump(h.type) or "Exception" in ast.dump(h.type)
                or "ModuleNotFoundError" in ast.dump(h.type) for h in node.handlers):
            # The fallback in the handler is guarded too: when it fails as well the feature is off.
            for child in node.body + [c for h in node.handlers for c in h.body]:
                for inner in ast.walk(child):
                    if isinstance(inner, ast.ImportFrom):
                        out.add(id(inner))
    return out


def _wanted():
    required, optional = {}, {}
    for path in sorted(PLUGIN.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        guarded = _guarded(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0 \
                    and node.module.split(".")[0] in HERMES_TOP:
                bucket = optional if id(node) in guarded else required
                for alias in node.names:
                    bucket.setdefault((node.module, alias.name), path.name)
    return required, optional


# Hermes v1.1 leaves a generated forwarder where a module moved (tools.bot_relay -> bots.relay,
# tools.bot_live_delivery -> bots.live_delivery, tools.approval -> approval.gate, tools.clarify_gateway
# -> approval.clarify_gateway, tools.process_registry -> terminal_backends.process_registry). Its
# source holds no definitions, so a name check has to read the module it points at.
_MOVED = re.compile(r"``([\w.]+)`` moved to ``([\w.]+)``")


def _resolve(root: Path, module: str):
    """The file that really defines ``module`` and its dotted name, following moved-module forwarders."""
    seen = set()
    while module not in seen:
        seen.add(module)
        file = _module_file(root, module)
        if file is None:
            return None, module
        moved = _MOVED.search(file.read_text(encoding="utf-8", errors="replace")[:600])
        if moved is None or moved.group(1) != module:
            return file, module
        module = moved.group(2)
    return None, module  # a loop of forwarders never arrives


def _missing(wanted) -> list:
    root, cache, missing = _root(), {}, []
    for (module, name), where in sorted(wanted.items()):
        file, real = _resolve(root, module)
        if file is None:
            missing.append(f"{module} (module gone; imported by {where})")
            continue
        have = cache.setdefault(real, _defined(file))
        if name not in have and _module_file(root, f"{real}.{name}") is None:
            missing.append(f"{module}.{name} (imported by {where})")
    return missing


def test_the_plugin_found_its_hermes_imports():
    required, optional = _wanted()
    assert len(required) + len(optional) > 40  # the scan itself works


def test_every_hermes_name_the_plugin_needs_exists():
    required, _ = _wanted()
    assert not _missing(required), "Hermes no longer has: " + "; ".join(_missing(required))


def test_names_behind_a_fallback_are_reported_not_failed(capsys):
    _, optional = _wanted()
    gone = _missing(optional)
    if gone:  # a feature is off on this Hermes; worth seeing in the log, not a failure
        print("Features that switch themselves off on this Hermes:", "; ".join(gone))


def _shim(path: Path, old: str, new: str):
    """What Hermes v1.1 leaves where a module moved: a generated forwarder naming its target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'try:  # Generated by scripts/move/generate_shims.py; do not edit.\n'
                    f'    """``{old}`` moved to ``{new}``."""\n    import importlib\n'
                    f'    _module = importlib.import_module("{new}")\nexcept Exception:\n    raise\n', encoding="utf-8")


def test_a_forwarding_shim_is_followed_to_the_module_it_moved_to(tmp_path, monkeypatch):
    (tmp_path / "bots").mkdir()
    (tmp_path / "bots" / "relay.py").write_text("def acquire_turn_lock():\n    pass\n", encoding="utf-8")
    _shim(tmp_path / "tools" / "bot_relay.py", "tools.bot_relay", "bots.relay")
    monkeypatch.setattr(sys.modules[__name__], "_root", lambda: tmp_path)
    assert _missing({("tools.bot_relay", "acquire_turn_lock"): "x.py"}) == []
    # A name the real module lacks is still reported, naming the module it was looked for in.
    gone = _missing({("tools.bot_relay", "nope"): "x.py"})
    assert len(gone) == 1 and "tools.bot_relay.nope" in gone[0]


def test_a_shim_chain_that_never_arrives_is_reported_not_looped(tmp_path, monkeypatch):
    _shim(tmp_path / "tools" / "a.py", "tools.a", "tools.b")
    _shim(tmp_path / "tools" / "b.py", "tools.b", "tools.a")
    monkeypatch.setattr(sys.modules[__name__], "_root", lambda: tmp_path)
    assert len(_missing({("tools.a", "x"): "x.py"})) == 1


def test_a_moved_module_that_is_really_gone_is_still_reported(tmp_path, monkeypatch):
    _shim(tmp_path / "tools" / "old.py", "tools.old", "nowhere.at_all")
    monkeypatch.setattr(sys.modules[__name__], "_root", lambda: tmp_path)
    gone = _missing({("tools.old", "x"): "x.py"})
    assert len(gone) == 1 and "gone" in gone[0]


def test_an_old_location_tried_after_the_new_one_is_a_guarded_fallback():
    tree = ast.parse("try:\n    from tools.new import x\nexcept ImportError:\n    from tools.old import x\n"
                     "from tools.plain import y\n")
    imports = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert [n.module for n in imports if id(n) in _guarded(tree)] == ["tools.new", "tools.old"]
