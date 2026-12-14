# YomkServerPy source distribution

- Repository: https://github.com/Solitude-5309/YomkServer
- Branch: python
- Commit: 9a2589a5e76c563d2fe18a9eeba99a51bd300ba6
- Version: 2.6.16
- License: Apache-2.0; complete text in LICENSE.txt.
- Source: local built distribution, lib/python3.11/site-packages/yomk/.
- Included: .py, .pyi and py.typed files; no upstream __pycache__ or .py.in files.

Local patches:

1. Rewrite absolute imports in .py files to the lan_mesh._vendor.yomk. prefix.
   The migration plan records 158 occurrences; this local build actually contains
   130 import statements and 2 comment examples, so 132 occurrences were rewritten.
   Type stubs are copied unchanged. No service logic is changed.
2. Add a top-level __init__.py containing only a module docstring, making this a
   regular package. Upstream domain _version.py files remain at 2.6.16.

2.6.16 已无 logging.basicConfig，旧去 logging 补丁不再需要；仍不使用进程级 _facade 全局 init。
Each LAN Mesh ServiceRuntime owns YomkServer.create() and its shutdown.
Runtime dependency: readerwriterlock.
