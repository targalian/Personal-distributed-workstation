YomkGraph 0.1.0, YomkServer feat/yomkgraph commit 1a89506354ccd72cfd592797eba84b719f27a07d, Tools/YomkGraph.
Copied from bundled yomkserverpy-modular skill on 2026-11-03.
Local change: server.py uses __package__ for vendored assets. LAN Mesh explicitly instruments ServiceRuntime for async completion; no PythonObserver hook.
`PythonObserver._resources()` now maps only whitelisted fields from `response.data.items` for YomkServerPy 2.6.16's `/YomkContext/all`, `/YomkEventLoop/all` and `/YomkFunctionPool/all` endpoints (previously returned empty resources and a warning).
