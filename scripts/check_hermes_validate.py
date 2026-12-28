#!/usr/bin/env python3
"""Run Hermes's own plugin validator on Winglet's plugin and fail when it finds a problem.

    python scripts/check_hermes_validate.py                       # runs `hermes plugins validate plugin --json`
    python scripts/check_hermes_validate.py --report report.json  # judges a saved report instead

It fails when any of the validator's checks fails, or when Winglet reaches into more private Hermes code than the
baseline in scripts/hermes_validate_baseline.json records (the validator lists these as warnings: they can break on
any Hermes release, which is how v1.1 broke us). It never changes the plugin, installs nothing, and the validator
itself only reads. Lower the baseline in the same change that removes a private use.
"""
import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASELINE = REPO / "scripts" / "hermes_validate_baseline.json"
KINDS = {"private_imports": "private core imports", "private_attributes": "private core attribute access"}


def _count(warning: str) -> int:
    """Uses named in one warning: those listed ("file.py:12 ") plus the "and N more" the validator elides."""
    more = re.search(r"\band (\d+) more\b", warning)
    return len(re.findall(r"\.py:\d+ ", warning)) + (int(more.group(1)) if more else 0)


def summarise(report) -> dict:
    checks = report.get("checks") if isinstance(report, dict) else None
    warnings = report.get("warnings") if isinstance(report, dict) else None
    out = {"valid_shape": isinstance(checks, list) and bool(checks) and all(isinstance(c, dict) for c in checks),
           "failed_checks": [], "private_imports": 0, "private_attributes": 0}
    if not out["valid_shape"]:
        return out
    out["failed_checks"] = [str(c.get("name")) for c in checks if not c.get("ok")]
    for text in warnings if isinstance(warnings, list) else []:
        for key, label in KINDS.items():
            if str(text).startswith(label):
                out[key] += _count(str(text))
    return out


def judge(report, baseline: dict, with_notes: bool = False):
    """The reasons this report should fail the gate (empty: it passes); with notes, also what could be tightened."""
    found, problems, notes = summarise(report), [], []
    if not found["valid_shape"]:
        problems.append("not a Hermes plugin validator report (no checks)")
    else:
        problems += [f"check failed: {name}" for name in found["failed_checks"]]
        for key, label in KINDS.items():
            now, allowed = found[key], int(baseline[key])
            if now > allowed:
                problems.append(f"{label} grew: {now} now, baseline {allowed}")
            elif now < allowed:
                notes.append(f"{key} is {now}, below the baseline {allowed}: lower the baseline")
    return (problems, notes) if with_notes else problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", help="a saved `plugins validate --json` report to judge instead of running Hermes")
    parser.add_argument("--command", default="hermes", help="how to run Hermes (default: hermes)")
    parser.add_argument("--plugin", default=str(REPO / "plugin"), help="the plugin directory to validate")
    parser.add_argument("--baseline", default=str(BASELINE))
    args = parser.parse_args(argv)
    try:
        baseline = json.loads(Path(args.baseline).read_text())
        baseline = {key: int(baseline[key]) for key in KINDS}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"FAIL: cannot read the baseline {args.baseline}: {exc}")
        return 1
    try:
        if args.report:
            text = Path(args.report).read_text()
        else:
            # The validator exits 1 when a check fails and still prints the report, so the exit code is not read.
            run = subprocess.run([*shlex.split(args.command), "plugins", "validate", args.plugin, "--json"],
                                 capture_output=True, text=True, timeout=600)
            text = run.stdout
        report = json.loads(text)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"FAIL: could not run or read the validator ({type(exc).__name__}): {exc}")
        return 1
    problems, notes = judge(report, baseline, with_notes=True)
    found = summarise(report)
    print(f"private core imports: {found['private_imports']} (baseline {baseline['private_imports']})")
    print(f"private core attribute access: {found['private_attributes']} (baseline {baseline['private_attributes']})")
    for line in notes:
        print(f"note: {line}")
    for line in problems:
        print(f"FAIL: {line}")
    print("Hermes plugin validator gate:", "FAILED" if problems else "passed")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
