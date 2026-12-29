"""A release must report one version through the API, plugin manifest and app."""

import json
from pathlib import Path

import yaml

from plugin.hub import VERSION


def test_app_plugin_api_and_dependency_lock_versions_agree():
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / "app/app.json").read_text(encoding="utf-8"))
    package = json.loads((root / "app/package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "app/package-lock.json").read_text(encoding="utf-8"))
    manifest = yaml.safe_load((root / "plugin/plugin.yaml").read_text(encoding="utf-8"))
    assert {VERSION, config["expo"]["version"], package["version"], lock["version"],
            lock["packages"][""]["version"], str(manifest["version"])} == {VERSION}


def test_manifest_comment_names_the_hermes_release_ci_is_pinned_to():
    """The 'Checked against' line in plugin.yaml must not fall behind the Hermes release the CI workflow installs."""
    import re
    root = Path(__file__).resolve().parents[1]
    pinned = re.search(r"ref: [0-9a-f]{40}\s+# v(\d+\.\d+\.\d+)", (root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    comment = re.search(r"(?m)^# Checked against Hermes (.+)$", (root / "plugin/plugin.yaml").read_text(encoding="utf-8"))
    assert pinned and comment
    assert pinned.group(1) in comment.group(1)
