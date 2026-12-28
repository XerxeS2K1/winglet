"""Importing Hermes inside a test run must not replace the test process.

On Hermes v1.1.2 the first `import hermes_bootstrap` (reached by any `tui_gateway` or `agent` import)
may call `os.execv` to relaunch under the install's own interpreter. That drops the pytest process
mid-run: exit status 1, no summary line. `HERMES_DISABLE_LAZY_INSTALLS=1` is Hermes's own switch
that turns the relaunch off, and tests/conftest.py must set it before anything imports Hermes.
"""
import os
import subprocess
import sys

import pytest

pytest.importorskip("hermes_bootstrap")


def test_conftest_switches_off_the_hermes_relaunch():
    assert os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") == "1"


def test_importing_the_gateway_keeps_this_interpreter():
    # A fresh process inheriting this test run's environment, as a spawned helper would.
    code = "import os, sys; import tui_gateway.server; print('pid', os.getpid(), sys.executable)"
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                          env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
    assert proc.returncode == 0, proc.stderr[-600:]
    # Hermes points stdout at stderr on import, so look in both.
    said = (proc.stdout + proc.stderr).split("pid ")[-1].split()
    assert said and said[1] == sys.executable, (proc.stdout, proc.stderr[-300:])
