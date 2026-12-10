"""Run the focused JavaScript extension audit regression tests."""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_audit_extension_javascript():
    node = shutil.which("node")
    if not node:
        import pytest

        pytest.skip("node is required for extension audit tests")
    result = subprocess.run(
        [node, str(ROOT / "tests" / "test_audit_extension.cjs")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "all audit extension checks passed" in result.stdout
