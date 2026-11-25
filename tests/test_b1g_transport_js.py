"""Run shared transport auth regressions with Node when available."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_mesh_transport_auth():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(root / "tests/js/mesh_transport_auth.test.js")],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
