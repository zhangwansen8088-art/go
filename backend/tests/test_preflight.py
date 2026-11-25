"""The static preflight (tools/preflight.py) runs with the suite.

Keeping it here means "tests pass" also means "no missing timeouts, no
leftover debug output, no secret shapes, no unguarded blank numbers".
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # repo root


def test_preflight_reports_a_clean_tree():
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "preflight.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout
