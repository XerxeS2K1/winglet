"""scripts/check_hermes_validate.py: Hermes's own plugin validator as a gate on Winglet's plugin.

The fixture is a real ``hermes plugins validate plugin --json`` report from Hermes v1.1.2 (trimmed isolation block).
It had one failed check, the capability probe, because the scratch environment it was captured in relaunches itself
while importing Hermes; the plugin's own registrations were recorded in that check's detail. The gate has to
treat that as a failure, not wave it through.
"""
import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_hermes_validate.py"
REAL = json.loads((ROOT / "tests" / "fixtures" / "hermes_validate_v1_1_2.json").read_text())


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("check_hermes_validate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def healthy():
    report = copy.deepcopy(REAL)
    for check in report["checks"]:
        check["ok"] = True
    report["ok"] = True
    return report


def test_the_counts_come_from_the_real_report(gate):
    assert gate.summarise(REAL)["private_imports"] == 169  # 10 listed + "and 159 more"
    assert gate.summarise(REAL)["private_attributes"] == 12  # 10 listed + "and 2 more"
    assert gate.summarise(REAL)["failed_checks"] == ["capability probe"]


def test_a_failed_check_fails_the_gate_and_names_it(gate):
    problems = gate.judge(REAL, {"private_imports": 169, "private_attributes": 12})
    assert problems == ["check failed: capability probe"]


def test_a_healthy_report_at_the_baseline_passes(gate):
    assert gate.judge(healthy(), {"private_imports": 169, "private_attributes": 12}) == []


def test_a_new_private_import_beyond_the_baseline_fails(gate):
    problems = gate.judge(healthy(), {"private_imports": 168, "private_attributes": 12})
    assert problems == ["private core imports grew: 169 now, baseline 168"]


def test_fewer_private_uses_than_the_baseline_pass_and_say_to_lower_it(gate):
    problems, notes = gate.judge(healthy(), {"private_imports": 200, "private_attributes": 12}, with_notes=True)
    assert problems == []
    assert any("lower" in n and "private_imports" in n for n in notes)


def test_a_report_that_is_not_the_validators_shape_fails_instead_of_passing(gate):
    for junk in ({}, {"ok": True}, {"ok": True, "checks": []}, []):
        assert gate.judge(junk, {"private_imports": 999, "private_attributes": 999}), junk


def test_the_baseline_file_matches_the_pinned_hermes_report(gate):
    baseline = json.loads((ROOT / "scripts" / "hermes_validate_baseline.json").read_text())
    assert baseline["hermes"] == "v1.1.2"
    assert (baseline["private_imports"], baseline["private_attributes"]) == (169, 12)


def test_main_reads_a_report_file_and_sets_the_exit_code(gate, tmp_path, capsys):
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(healthy()))
    bad.write_text(json.dumps(REAL))
    assert gate.main(["--report", str(good)]) == 0
    assert gate.main(["--report", str(bad)]) == 1
    out = capsys.readouterr().out
    assert "check failed: capability probe" in out and "private core imports: 169" in out


def test_an_unreadable_report_is_a_failure_not_a_crash(gate, tmp_path, capsys):
    (tmp_path / "x.json").write_text("not json")
    assert gate.main(["--report", str(tmp_path / "x.json")]) == 1
    assert gate.main(["--report", str(tmp_path / "missing.json")]) == 1


def test_a_missing_hermes_command_is_a_failure_with_a_reason(gate, capsys):
    assert gate.main(["--command", "definitely-not-a-hermes-binary"]) == 1
    assert "could not run" in capsys.readouterr().out


def test_the_real_validator_output_is_understood(gate, tmp_path):
    """Run the installed Hermes's real validator on a tiny plugin and feed its real output through the gate."""
    pytest.importorskip("hermes_cli.main")
    plugin = tmp_path / "tiny"
    plugin.mkdir()
    (plugin / "plugin.yaml").write_text('name: tiny\nversion: 0.1.0\ndescription: tiny\nrequires_hermes: ">=0.22.7"\n')
    (plugin / "__init__.py").write_text("def register(ctx):\n    pass\n")
    zero = tmp_path / "zero.json"
    zero.write_text('{"private_imports": 0, "private_attributes": 0}')
    command = f"{sys.executable} -m hermes_cli.main"
    assert gate.main(["--command", command, "--plugin", str(plugin), "--baseline", str(zero)]) == 0


def test_a_missing_baseline_file_is_a_failure(gate, tmp_path, capsys):
    report = tmp_path / "r.json"
    report.write_text(json.dumps(healthy()))
    assert gate.main(["--report", str(report), "--baseline", str(tmp_path / "none.json")]) == 1
    assert "baseline" in capsys.readouterr().out
