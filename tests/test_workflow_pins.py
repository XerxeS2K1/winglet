"""Every action a workflow runs is pinned to a full commit SHA with its version in a trailing comment.

A movable tag (``@v4``) can be rewritten, which would run someone else's code in the jobs that hold the Android
signing key and a repository-writing token. Dependabot's github-actions ecosystem moves the SHAs.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
PINNED = re.compile(r"^[\w./-]+@[0-9a-f]{40}\s+#\s*v\d")


def _uses():
    for path in WORKFLOWS:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            match = re.match(r"\s*-?\s*uses:\s*(.+?)\s*$", line)
            if match:
                yield path.name, number, match.group(1)


def test_there_are_workflows_with_actions():
    assert WORKFLOWS and list(_uses())


def test_every_action_is_pinned_to_a_commit_sha():
    loose = [f"{name}:{number} {ref}" for name, number, ref in _uses()
             if not ref.startswith("./") and not PINNED.match(ref)]
    assert not loose, "pin these to a 40-character commit SHA with the version in a comment: " + "; ".join(loose)


def test_dependabot_keeps_the_pins_current():
    text = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'package-ecosystem: "github-actions"' in text


def test_release_workflow_is_read_only_except_the_publishing_job():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    writers = [name for name, job in workflow["jobs"].items() if (job.get("permissions") or {}).get("contents") == "write"]
    assert writers == ["release"], writers
