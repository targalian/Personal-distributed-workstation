# 认证面三面清扫表（B1-auth 系列）

> **代号说明（2026-11-27）**：本系列（`B1`／`B1b`～`B1k`，白名单 A 分级放行 + 认证面清扫）正式记作 **B1-auth**；
> 最小可用路线图里的 **B1**（Bot 实体与状态机）记作 **B1-bots**，是另一件事。两套编号曾同名，勿混。

基线：`e8b1ceb`；日期：2026-11-25。**只读产出，不含代码改动。**
目的：连续四轮「服务端变严、客户端没跟上」之后，先枚举全部认证面，再按表批修复范围。
行号均以 `e8b1ceb` 为准；引用前先复核。

## 最终状态（2026-11-27，已推送定稿）

本文档**同时是下一轮安全审计的起点清单**（Chief 2026-11-26 指定），不是一次性清单。
状态口径：**已修** = 代码已改 + 测试落地 + 已推 `origin/CN`；**待修** = 已确缺口、未拍板或未开工；**接受/设计/无缺口** = 明确不改，留档备查。

推送范围：`fb2e78d..4ca1f35`（22 个提交），远端 `origin/CN` = `4ca1f35`，本地与远端一致。
计数：13 条可修 = **已修 12 + 待修 1**；另 3 条为设计/接受/无缺口（不计入缺口数）。

| 编号 | 面 | 最终状态 | 落点（提交） | 说明 |
|---|---|---|---|---|
| W1 | WS | **已修** | `6fd42c8` | 判据改 `identity_required()`，凭据解析走 `resolve_request_identity()`；strict 匿名/错 token → 4401 |
| W2 | WS | **已修** | `6fd42c8` | `/ws/worker` 空 expected 一律拒；匿名 `usage_batch` 不落库、事件不进总线 |
| W3 | WS 客户端 | **已修** | `6fd42c8` | 不再因 `auth_enabled=false` 清凭据；Node transport 用例钉住 |
| W4 | WS | 设计 | — | strict 部署 Worker 必须预置 token，记为已知行为；不改 |
| F1 | 前端策略 | **已修** | `6fd42c8` | `auth-token` 增 `auth_required`；客户端只读它 |
| F2 | 前端策略 | **已修** | `6fd42c8` | 仅 `!role` 清凭据；`mesh_token` 非空即存 |
| F3 | 前端策略 | **已修** | `6fd42c8` | 401 后 re-ensure，UI 判据改 `authRequired` |
| F4 | 前端策略 | **已修** | `6fd42c8` | `required = authRequired && !role` |
| F5 | 前端策略 | **已修** | `6fd42c8` | WS 拦截判据改 `authRequired` |
| F6 | 前端策略 | **已修** | `6fd42c8` | SPA 判据改 `authRequired`，产物已重建；`index.html` 引用 `index-C3vs99MS.js` / `index-D6QBPRsO.css`，与 assets 实际文件一致（2026-11-27 复核） |
| F7 | 前端策略 | **已修** | `6fd42c8` | TasksPage 判据改 `authRequired` |
| H1 | HTTP（Worker 入站） | **待修（R3）** | — | Worker 进程仍未接线：`/tasks/execute`、`/shared`、`/pm/*`、`/api/p2p/receive` 匿名。修它 = 行为变更（现有 Worker 必须补 token），**等用户拍板**；未批前保持现状、不预改 |
| H2 | HTTP | **已修** | `1b347e0` | 匿名 `auth-token` 返回 `users: []` |
| H3 | HTTP | 接受 | — | `/health`、`/api/health` 匿名探活，只含版本/运行时长（device_id 已移除） |
| H4 | HTTP 出站 | 无缺口 | — | b1f A 表 42 条出站调用均已带凭据，本轮复核无新增 |
| H5 | HTTP | **已修** | `1b347e0` | `X-API-Key` 改 `hmac.compare_digest`；B1j 再补非 ASCII/空串 → 401 |

**审计时可直接带的遗留线索**（不在上表 13 条内，但同批发现）：
- `AuthDependency` 对无效 token 返回 403（应为 401），当前无实际端点使用，记为**潜在项**；
- 局域网共享密码比较（`quicklan-main/src-tauri/src/library.rs` `password_matches`）已修并编译验证（`2bd91a5`，`cargo test` 10 passed），属 P0 单列项而非本表条目；
- 评测口径未定：`--mode multi` 轻量多 Agent 评测仍等预算批准。

## 0. 结论

- **WS 面**：2 个端点、2 条缺口，同一根因（握手判据只认 `mesh_auth_enabled()`，未复用统一身份判定）。
- **前端策略面**：3 个客户端（dashboard / SPA / transport）、7 个消费点，同一根因（把 `auth_enabled` 当「是否需要身份」，并用它决定清不清凭据、显不显示登录、连不连 WS）。
- **HTTP 面**：b1f A 表 42 条**出站**调用已覆盖，本轮复核无新增缺口；但发现 2 条**入站**未覆盖——Worker 进程从未启用认证（高危，先于本轮存在）、auth-token 匿名返回用户名单（低）。
- 三面共 **13 条可修**（W4/H3/H4 为设计、接受、无缺口，不计）；归并为 **3 个根因（11 条）+ 2 个独立小项（2 条）**；修 3 处 helper 即可覆盖前 11 条。
- **计数说明**：H1 只归 R3（Worker 进程未接线），不再同时标在 R1 下；R1 只含 W1、W2。

## 1. 根因归并

| 根因 | 一句话 | 覆盖条目 | 修一处够吗 |
|---|---|---|---|
| **R1** 服务端判据未统一 | 中间件用 `identity_required`，WS 握手各自写 `mesh_auth_enabled()` | W1、W2（2 条） | 抽一个 `identity_required()` 公共函数，2 个端点复用即可 |
| **R2** 客户端把布尔当策略 | 只有 `auth_enabled` 可读，客户端无法区分「mesh 认证关」与「必须身份」 | W3、F1–F7（8 条） | `auth-token` 增一个 `auth_required` 字段，客户端只改判据来源 |
| **R3** Worker 进程序从未接线 | `worker.py:385` 是空操作，Worker 全部端点匿名 | H1（1 条） | 一处启动配置，但属**行为变更**，需单独拍板 |
| 独立低 | 匿名用户名单、API Key 非常数时间比较 | H2、H5（2 条） | 顺带修 |

## 2. 表 W：WebSocket 面

| 编号 | 位置 | 缺口（`strict + auth_enabled=false`） | 根因 | 修法 | 测试点 |
|---|---|---|---|---|---|
| W1 | `lan_mesh/station_api.py:97-138`（判据在 109） | 匿名可连 `/ws`；一连上就收到 `hosts`（设备名/IP/共享目录）并订阅全部事件总线事件。只读、无注入面。 | R1 | 判据改 `identity_required()`；凭据解析改 `resolve_request_identity()`——注意 `resolve_role()` 在 auth 关闭时不认 mesh token，直接用它会漏掉节点令牌；仍以 4401 关闭 | strict 匿名 / 错误 token → 4401；有效用户 token → 可连；有效 mesh token → 可连；auto+无用户 → 仍匿名可连（兼容） |
| W2 | `lan_mesh/station_api.py:140-187`（判据在 153） | 匿名可连 `/ws/worker`；可发 `usage_batch` 写用量账（secretary 活跃时）、可 `publish_event` 任意事件广播给所有浏览器。**有写面，不只是泄露。** | R1 | 判据改 `identity_required()`；token 与 `get_mesh_auth_token()` 比较前**两端都必须非空**再恒定时间比较（空 expected 一律拒）；query token 通道保留（Worker 客户端无 header 注入点） | strict 匿名 → 4003；匿名 `usage_batch` 不落库、事件不进总线；正确 token → ack ok；auto+无用户 → 保持匿名（兼容） |
| W3 | `lan_mesh/web/static/mesh_transport.js:79-82` | 客户端取 `userToken || meshToken` 作子协议；但 strict 下 `auth-token` 回 `auth_enabled=false`，`ensure()` 已把 mesh token 清掉——W1 修好后**持有效节点令牌的 boss 也会连不上** | R2 | 随 R2：不因 `auth_enabled=false` 清凭据 | strict+auth off，预置 boss/mesh token → WS 可连 |
| W4 | `lan_mesh/model_resources.py:110-127` | Worker→Secretary 的 `/ws/worker` 直推 URL 只在有 `state.mesh_token` 时带 token；strict 部署无 token 时握手 401 | 设计 | 不改。已有 HTTP 批量兜底（b1f A 表）；记为「strict 部署 Worker 必须预置 token」的已知行为 | 无 token 时 ack 失败不崩溃、回落 HTTP（可选） |

## 3. 表 F：前端策略面（`auth_enabled` 消费方）

| 编号 | 位置 | 消费点行为（strict+auth off） | 根因 | 修法 | 测试点 |
|---|---|---|---|---|---|
| F1 | `mesh_transport.js:31` | `authEnabled = Boolean(data.auth_enabled)` → false 被当成「服务端不要身份」 | R2 | 服务端 `auth-token` 增 `auth_required`（= `identity_required()`）；客户端读它，`auth_enabled` 只表达 mesh 认证开关 | `auth-token` 三组合断言（strict+off / users / auto） |
| F2 | `mesh_transport.js:33-34` | `if (!role || !authEnabled) clearMeshToken()`；且只回 `auth_enabled` 才存 `mesh_token`。持有效节点令牌也会在第一跳后丢 | R2 | 仅 `!role` 时清凭据；`mesh_token` 非空即存，不看开关 | Node 单测：带 token + `auth_enabled=false` → 不清 |
| F3 | `mesh_transport.js:60-64` | 401 后 re-ensure、`role` 空触发 `onAuthRequired`，但 UI 用 `authEnabled` 判断 → 不显示登录 | R2 | UI 判据改 `authRequired` | 手测 / 静态断言 |
| F4 | `dashboard/auth.js:16,24,33` | `required = authEnabled && !role` → 不显示登录横幅、数据区照常渲染、秘书按钮不禁用；用户看到空表和 401 | R2 | `required = authRequired && !role` | 同上 |
| F5 | `dashboard/shell.js:131,135` | `authEnabled && !role` 才拦 WS → strict 下匿名连 `/ws` | R2 | 改 `authRequired` | 同上 |
| F6 | `webui/src/App.tsx:51,171-172` | 横幅不显示、WS 状态误报「已连接/离线」且无提示 | R2 | 同上 + **重建 SPA 产物并核对 `index.html` 哈希** | 构建后哈希核对 |
| F7 | `webui/src/pages/TasksPage.tsx:64` | 同判据匿名连 `/ws` 刷新任务 | R2 | 同上 | 同上 |

**排除**：`quicklan-main/`（Tauri P2P 文件应用）不消费 Station 的 HTTP/WS 认证，不在本表。

## 4. 表 H：HTTP 面（b1f 表之外补缺）

| 编号 | 位置 | 缺口 | 根因 | 修法 | 测试点 |
|---|---|---|---|---|---|
| H1 | `lan_mesh/worker.py:383-387` | **Worker 进程从未启用认证**：`if mesh_auth_enabled(): configure_mesh_auth(True, …)` 在 Worker 进程里是空操作（本进程没人先设 `_mesh_auth_enabled`）。于是 `/tasks/execute`、`/shared`、`/pm/*`、`/api/p2p/receive` 全部匿名；`strict` 在 Worker 上完全不生效。**先于本轮存在，不是 B1f 引入。** | R3 | Worker 启动按 `cfg.security.auth_enabled` 配置，并调用 `configure_bootstrap_mode(cfg.security.bootstrap_mode)`；token 解析复用 Worker 现有凭据（config/env/`~/.lan_mesh/mesh_token`）。**这是行为变更：Worker 端点将开始要求 Bearer，需单独拍板。** | strict 匿名 `POST /tasks/execute` → 401；带 token → 200；auth off → 保持现状 |
| H2 | `lan_mesh/station_routes_basic.py:266` | `auth-token` 匿名返回 `users` 名单（成员姓名，无 token） | 独立低 | 未认证（identity 为空）时 `users: []` | 匿名 `users==[]`；登录 boss 可见 |
| H3 | `/health`、`/api/health` 匿名 | 返回版本/运行时长（device_id 已移除），探活需要 | 接受 | 不改，记录 | — |
| H4 | b1f A 表 42 条出站调用 | 已全部带凭据；本轮复核无新增 | — | 不改 | 复用 b1f 测试 |
| H5 | `station_routes_common.py:418` | `X-API-Key` 用 `!=` 比较，非常数时间（内网低风险） | 独立低 | `hmac.compare_digest`（可选） | 无 |

> 补充事实：`_PUBLIC_ALWAYS` 含 `/health`、`/api/health`、`/`、`/spa`、`/sw.js`、`/api/station/auth-token`；strict 下 `is_public_path()` 对其余路径一律 False，白名单面本身没有漏口（`/spa` 与 `/spa/`、`/static/` 边界 b1e 已修）。

## 5. 修复顺序与预算建议

1. **R1 + R2 一批**（同一根因链，必须一起改，否则 WS 一收紧客户端就连不上）：
   - helper：`identity_required()` 1 个（中间件 + 2 个 WS 复用）
   - 端点：`/ws`、`/ws/worker` 2 处
   - 响应：`auth-token` 增 `auth_required` 1 字段（H2 可顺带）
   - 前端：`mesh_transport.js` + `dashboard/auth.js` + `dashboard/shell.js` + SPA 2 文件（需重建产物）
   - 估 **8–14 点**（1 次实现 + 1 次评审）
2. **R3（H1）单独一单**：先拍板「Worker 端点开始要求 Bearer」这个行为变更，再开工。估 4–6 点 + 评审。
3. **H5** 可选，随手带上。

## 6. 验收总表（修复后）

| 场景 | 期望 |
|---|---|
| strict + auth off，匿名 `/ws` | 4401 |
| strict + auth off，匿名 `/ws/worker` | 4003；`usage_batch` 不落库、事件不进总线 |
| strict + auth off，匿名 `/api/station/auth-token` | `role=""`、`mesh_token=""`、`auth_required=true`、`users=[]` |
| strict + auth off，持 boss/user token | WS 可连；`auth-token` 回角色（boss 可获 mesh token） |
| auto + 无用户（默认单用户） | 行为不变：WS 匿名可连、register/heartbeat 可匿名 |
| strict + auth off，Worker 主机匿名 `/tasks/execute` | 401（H1 修后） |
| 回归 | 全量 pytest + `sync_docs` + SPA `npm run build`（哈希与 `index.html` 一致） |

## 7. 下一轮安全审计输入（2026-11-28 追加，**必须开单，不许只留备注**）

### A1. `/ws` 匿名拒绝的真实传输语义未被覆盖（新发现）

- **事实**：0.41.16 上线回归用**真实 uvicorn 进程**（端口 45999、独立 DB）实测，匿名连 `/ws` 得到的是**握手阶段 HTTP 403**；而现有测试（`tests/test_b1g_auth_surface.py` 等）用 `TestClient` 断言的是 **4401** 关闭码。
- **含义**：测试从未在真实传输层验证过 WS 拒绝语义。Starlette 对「accept 前 `close(code)`」的实现在 HTTP 层表现为 403（不发送 4401 关闭帧），所以**契约写的是 4401，客户端看到的是 403**。
- **处置三选一（开单时必须选一个写明）**：
  1. **改测试断言**对齐真实的 403，并在测试注释里说明「为何不改代码」；
  2. **补一条真 uvicorn 传输层用例**（起临时端口、真实握手），覆盖「accept 前 close」这一分支，保留 4401 契约只在 TestClient 侧；
  3. **认定 403 不符契约、改代码**（例如 `accept()` 后再 `close(4401)`，或改用 `WebSocketException` 携带关闭码），并同步所有相关测试与前端处理。
- **影响面**：`mesh_transport.js` 与 SPA 对握手失败的处理（是否区分 403 与 4401）；不影响现有匿名拒绝这件事本身（两种都拒绝）。
- **优先级建议**：P2（不构成越权，属契约/可观测性一致性）；**不得静默关闭**。

**根因（2026-11-30 实测确认，引用时用这段原话）**：

> ASGI 规定「在 `accept` 之前 `close`」必须表现为**握手失败**（HTTP 403），关闭码传不到客户端；
> `TestClient` 是进程内 ASGI 模拟，直接把 `close(code=...)` 变成 `WebSocketDisconnect(code=...)`，
> 所以测试看到 4401/4003、真实客户端只看得到 403 —— 两层观察的是不同东西，**没有谁「说谎」**。

**2026-11-30 实测补充**（真 uvicorn + loopback，探针 `_a1probe/probe.py`）：匿名 `/ws` 与匿名
`/ws/worker` 均为 `InvalidStatus` + `response.status_code == 403`；`/ws` 带合法用户子协议
`token.<boss>`、`/ws/worker` 带合法网格 token 均能连接建立。

**处置决定（2026-11-30，Token管家 批 7–8 点，排在 12-01 周额度重置后）**：选**方案 2**——
补真实 uvicorn 传输层用例，生产代码零改动。方案 1 按字面不可行（`TestClient` 拿到的就是 4401，
把断言改成 403 只会把绿测试改红，剩下能做的只有弱化断言）；方案 3 逆 ASGI 规范且要动认证面。
实施方案、四条用例与验收口径见 `docs/reference/a1-ws-denial-plan.md`。
