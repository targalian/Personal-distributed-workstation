"""Isolate pytest file logging before project modules are imported."""

import os
import tempfile
from pathlib import Path


_log_dir = Path(tempfile.mkdtemp(prefix="lan_mesh_pytest_"))
os.environ.setdefault("LAN_MESH_LOG_FILE", str(_log_dir / "lan_mesh.log"))
