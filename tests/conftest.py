"""Isolate pytest file logging before project modules are imported."""

import os
import tempfile
from pathlib import Path


_log_dir = Path(tempfile.mkdtemp(prefix="lan_mesh_pytest_"))
# 测试必须永远写临时日志：外部若把 LAN_MESH_LOG_FILE 指向真实 Station 日志，
# setdefault 会保留它并让本轮测试污染生产日志，所以这里直接覆盖。
os.environ["LAN_MESH_LOG_FILE"] = str(_log_dir / "lan_mesh.log")
