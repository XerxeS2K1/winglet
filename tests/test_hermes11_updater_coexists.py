"""Hermes 1.1's unattended plugin updater and Winglet's own updater (plugin/self_update.py) must not both update.

Winglet installs itself with ``hermes plugins install XerxeS2K1/winglet/plugin --ref <sha> --force --no-enable``: a
GitHub subdirectory, which Hermes records in its install sidecar but leaves with no ``.git``. Hermes 1.1 sorts such
a directory as "drift" and never updates it by itself, so Winglet's updater stays the only one. These tests use the
installed Hermes's real classifier; they skip on a Hermes without it (before 1.1 there is no unattended updater).
The install command itself is pinned by test_plugin_update_install.py.
"""
import json

import pytest

provenance = pytest.importorskip("hermes_cli.plugins_provenance")
updates = pytest.importorskip("hermes_cli.plugins_updates")


def install_like_winglet(tmp_path, with_git=False):
    plugins = tmp_path / "plugins"
    (plugins / "winglet").mkdir(parents=True)
    (plugins / "winglet" / "plugin.yaml").write_text("name: winglet\nversion: 0.0.0\n")
    if with_git:
        (plugins / "winglet" / ".git").mkdir()
    row = {"source": "github:XerxeS2K1/winglet/plugin", "revision": "a" * 40, "pinned": True}
    (plugins / ".install-metadata.json").write_text(json.dumps({"winglet": row}))
    return plugins


def test_a_subdirectory_install_is_drift_so_hermes_never_updates_it(tmp_path):
    found = {p.name: p for p in provenance.plugins_provenance(install_like_winglet(tmp_path))}
    assert found["winglet"].klass is provenance.ProvenanceClass.DRIFT
    result = updates.check_local_provenance(found["winglet"])
    assert not result.update_available and not result.needs_fixing
    assert "reinstall from the recorded source" in result.reason


def test_the_pin_alone_would_also_keep_hermes_off_it_even_if_a_checkout_appeared(tmp_path):
    found = {p.name: p for p in provenance.plugins_provenance(install_like_winglet(tmp_path, with_git=True))}
    assert found["winglet"].klass is provenance.ProvenanceClass.GIT
    result = updates.check_local_provenance(found["winglet"])
    assert result.update_available is False and result.reason.startswith("pinned @ aaaaaaaaaaaa")
