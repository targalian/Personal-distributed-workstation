# A1 处置预案：匿名 `/ws` 的「真实 403 vs 测试 4401」

日期：2026-11-30 ｜ 来源：`docs/reference/b1g-auth-surface-sweep.md` 第 7 节 A1 ｜ 状态：**预案，未改代码**
性质：审计项，P2。**不得静默关闭**，也不得在 B3 一类功能单里顺带做掉。

## 结论

推荐 **方案 B：保留现有安全语义，补一条真实 uvicorn 传输层用例**。

理由一句话：`close` 发生在 `accept` 之前时返回 HTTP 403 是 **ASGI 规范要求的行为**，不是缺陷；
真正的漏洞在**测试从没在真实传输层验过**。补覆盖比改代码风险低、口径也更准。

## 一、实测事实（2026-11-30 18:03，真 uvicorn + loopback）

探针：`_backup\work_station-gitee-20261113\_a1probe\probe.py`（一次性，不入仓库）。
做法：`socket.bind(("127.0.0.1", 0))` + `uvicorn.Server(..., sockets=[sock])` 起真服务，
用 `websockets`（客户端）发真实握手。

| 请求 | 真实 uvicorn（客户端可见） | TestClient（进程内 ASGI） |
|------|---------------------------|---------------------------|
| 匿名 `GET /ws` | **握手失败 HTTP 403**（`websockets.InvalidStatus`，`response.status_code == 403`） | `WebSocketDisconnect`，`code == 4401` |
| `/ws` + 子协议 `token.qa-boss`（合法 boss） | 连接建立，首帧 `type=hosts` | 同左 |
| 匿名 `GET /ws/worker` | **握手失败 HTTP 403** | `WebSocketDisconnect`，`code == 4003` |
| `/ws/worker?token=mesh-tk`（合法 mesh token） | 连接建立 | 同左 |

**根因**：ASGI 规定「在 `accept` 之前 `close`」必须表现为**握手失败**（HTTP 403），关闭码传不到客户端。
`TestClient` 是进程内 ASGI 模拟，直接把 `close(code=...)` 变成 `WebSocketDisconnect(code=...)`，
所以测试看到 4401/4003、真实客户端只看得到 403 —— 两层观察的是不同东西，**没有谁「说谎」**。

影响面：三个前端 WS 客户端（`lan_mesh/web/static/dashboard/shell.js:190`、`webui/src/App.tsx:54`、
`webui/src/pages/TasksPage.tsx`）都只做 `onclose → 重连`，**不区分关闭码**；所以对现有 UI 而言
403 与 4401 行为一致（都表现为连不上、3 秒后重连）。

## 二、三个方案

### 方案 A：改测试「对齐 403」

**按字面不可行**：`TestClient` 拿到的就是 4401，把断言改成 403 只会把绿测试改红，
而不是让它变真。真要做「对齐」，只能退化成「只断言被拒、不断言具体码」——
这是**放宽断言**，与「不许把红改成绿 / 不许弱化断言」的原则冲突。

| 项 | 内容 |
|----|------|
| 改动文件 | 仅 `tests/test_b1g_auth_surface.py`（删除 3 处 4401/4003 精确断言）、`tests/test_web_functionality.py:89` |
| 前端影响 | 无 |
| 验证方式 | 单跑两个测试文件 |
| 预计点数 | 1（纯测试改动） |
| 风险 | **口径漏洞没被消除**，只是不再被测试声张；不建议 |

### 方案 B：补真实 uvicorn 传输层用例（推荐）

新增独立用例文件，复用仓库已有的「预绑定 socket + `uvicorn.Server(sockets=[sock])`」模式
（现成先例：`tests/test_network_service_integration.py:27-30`），不引入新依赖
（`websockets` 已在依赖里；`uvicorn` 已是运行依赖）。

用例清单（4 条）：
1. 匿名 `/ws` → 握手 `HTTP 403`；
2. `/ws` + `token.<boss>` 子协议 → 连接建立且首帧 `type=hosts`；
3. 匿名 `/ws/worker` → 握手 `HTTP 403`；
4. `/ws/worker?token=<mesh>` → 连接建立。

另外在 `tests/test_b1g_auth_surface.py` 文件头加一行注释，说明「4401/4003 是进程内 ASGI 语义，
真实传输见 `test_ws_transport_auth.py`」——**只加注释，不动断言**。

| 项 | 内容 |
|----|------|
| 改动文件 | 新增 `tests/test_ws_transport_auth.py`；`tests/test_b1g_auth_surface.py` 仅加注释 |
| 生产代码 | **零改动** |
| 前端影响 | 无 |
| 验证方式 | 单跑新文件（4 passed）→ 单跑 `test_b1g_auth_surface.py`（原有 4401 断言仍绿，证明两层都被覆盖）→ 全量 pytest（基线 22 failed 不得变化） |
| 预计点数 | 实现 3–4 + 评审 4 = **7–8** |
| 风险 | 低。唯一坑：`websockets` 异常类名随版本变（12.x `InvalidStatus`、更早 `InvalidStatusCode`），断言应取 `getattr(exc, "response", None).status_code` 并回退到字符串匹配「403」，**不要绑定类名** |

### 方案 C：认定 403 不符契约，改成「先 accept 再 close(4401)」

| 项 | 内容 |
|----|------|
| 改动文件 | `lan_mesh/station_api.py`（`/ws` 的 4401、`/ws/worker` 的 4003 两处，约 6–10 行） |
| 测试改动 | `tests/test_b1g_auth_surface.py` 的 `rejected()` 辅助函数语义要改写（从「连接即抛」改成「连上后收关闭码」），3 处调用点随之调整；`tests/test_web_functionality.py:89` 复核 |
| 前端影响 | 代码不用改（都只重连），但**交互语义变了**：未认证客户端会先握手成功、再被 4401 关掉；`App.tsx` 靠 `onopen` 置 online，可能出现「短暂 online → offline」闪动，需要人工跑一次 UI 观察 |
| 验证方式 | 单跑两个 WS 测试文件 + 真 uvicorn 探针看「握手成功 + close 4401」 + 前端人工确认无闪动 + 全量 |
| 预计点数 | 实现 4–5 + 评审 4 = **8–9** |
| 风险 | 中。逆 ASGI 规范（close-before-accept 本就是标准拒绝姿势）；给未认证 peer 一次成功握手；改动碰到认证面，属敏感区，评审要求更高 |

## 三、执行清单（方案 B，供明天一批直接开）

1. codex 任务书：新增 `tests/test_ws_transport_auth.py` 四条用例 + `test_b1g_auth_surface.py` 文件头注释；
   **明确写死「不要跑全量 pytest，只跑这两个文件」**，并抄一遍「方案 A 的写法禁止」（不许弱化断言）。
2. 我方验收：新文件 4 passed；`test_b1g_auth_surface.py` 原断言仍绿；全量 `22 failed` 基线不变；
   另用一次性探针在真 uvicorn 上复看 403 / 连接建立两种形态（已有 `_a1probe/probe.py` 可直接复用）。
3. 评审：`-Base origin/CN -Focus "403 真实断言、4401 未弱化、正例仍连得上、无新依赖"`。
4. A1 关闭条件：新用例进主线并绿；`b1g-auth-surface-sweep.md` 第 7 节把 A1 标为「已覆盖」。

## 四、附带观测（不属于 A1，单独记）

1. **依赖漂移**：`pyproject.toml` / `requirements.txt` 写 `websockets>=12.0,<14.0`，本机实际装的是 **16.1.1**。
   会掩盖「按锁定版本跑不通」这类问题；建议下次动依赖时核对，不在 A1 里改。
2. **B3 恢复日志不进文件日志**：`BotRegistry.recover()` 与 `startup_event` 的冷恢复提示用的是 `print()`，
   而 `~/.lan_mesh/lan_mesh.log` 只收 `logging` 框架输出 → 文件日志里 `[Bot]` 行数为 **0**，
   即使 WARN 真触发也看不到。观测性缺口，建议后续把这几行改成 `logger.warning/info`（保留 print 亦可），
   独立开小单，不在 A1 里做。
