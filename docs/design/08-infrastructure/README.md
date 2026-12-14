# 08 基础设施

横切关注点：配置、日志、事件总线、错误追踪、评级、启动自检、旧版路由。

## 模块清单

<!-- AUTO:module-list -->
| 文件/目录 | 职责一句话 |
|---|---|
| api.py | FastAPI 路由层 - Worker API (装配入口) |
| application_lifecycle.py | Explicit background ownership, cooperative stop and hierarchical service shutdown. |
| component_service.py | Yomk component composition with explicit owners and compatibility method dispatch. |
| config.py | 配置管理 - 基于 Pydantic 的强类型配置校验 |
| error_tracker.py | F1.4: 本地错误聚合追踪 |
| event_bus.py | Station 事件总线 (M5)。 |
| host_rating.py | 主机评级系统 — 基于硬件配置自动计算能力等级 |
| lan_mesh/_vendor/yomk/ | YomkServerPy 2.6.16 固定源码、Apache-2.0 许可证及上游变更记录 |
| logger.py | LAN Mesh 结构化日志系统 |
| preflight.py | 启动前自检模块 - 在程序启动时检查所有前置条件 |
| service_context.py | Explicit Station service dependencies and Secretary availability policy. |
| service_http.py | FastAPI adapter preserving endpoint signatures over Yomk service requests. |
| service_runtime.py | Instance-scoped YomkServerPy runtime and typed service invocation boundary. |
| version.py | Product version from VERSION.json in a checkout, or wheel metadata after installation. |
| worker_routes_basic.py | Worker 基础路由 — 本机信息/共享文件/任务执行 (iter-31 拆分产物) |
| worker_routes_p2p.py | Worker P2P 路由 — 主机间消息接收 (iter-31 拆分产物) |
| worker_routes_pm.py | Worker 角色与 PM 路由 — 角色管理/PM 生命周期/子 Agent 管理 (iter-31 拆分产物) |
| yomk_graph.py | Optional instance-scoped YomkGraph metadata and asynchronous request observation. |
<!-- /AUTO:module-list -->
---

## config.py — 配置管理

Pydantic 强类型校验，读取 config.yaml 与环境变量，提供全局配置访问。
关键段: 端口、security.auth_enabled、发现参数、同步间隔。

**observability 段** (iter-43): 任务停滞检测参数配置化 —
`stall_check_interval` (后台检查周期, 秒, 实际最小 10, 默认 60) /
`stall_minutes` (停滞判定阈值, 分钟, 默认 30, ≤0 禁用检测与告警)；
Secretary 激活时由 station_controller 读取驱动 `start_stall_watcher`；
缺省段回退默认值兼容旧配置。

**observability 日志修剪字段** (iter-54, 补强#2): `log_retention_days`
(日志保留天数, 默认 30, ≤0 禁用修剪) / `log_prune_interval_hours`
(修剪周期, 小时, 实际最小 1, 默认 24, ≤0 禁用) / `log_vacuum`
(修剪后执行 VACUUM, 默认 true)；由 station_controller `_prune_loop`
节流驱动 `Database.prune_logs()` (llm_call_log/chat_history/
resource_usage_log 仅删已上报/progress_reports/heartbeat_log 固定 24h)。

**observability API 限流字段** (iter-57, 补强#5): `api_rate_limit`
(严格桶, req/min, 默认 120, 未认证流量防滥用) /
`api_rate_limit_trusted` (信任桶, req/min, 默认 1000, 携带合法
mesh token 的并发负载 — 20 并发任务 + UI 轮询不误伤)；≤0 禁用
对应桶；由 station_controller 启动时注入 `configure_rate_limit`。

**observability 自愈写动作配额字段** (iter-60, F4.2 全自动闭环):
`auto_heal_daily_limit` (写动作 rotate_key/switch_pool 每类别每日
自动执行上限, 默认 3, 0=禁止写动作自动执行)；由守护扫描读取驱动
配额护栏 (见下「自动自愈守护」段)。

**security.users 多用户表** (iter-58, 补强#6 F5.2): `users` 列表
(每项 name/role/token, role ∈ boss|operator|viewer, 缺省 viewer)；
空列表 = 关闭多用户权限 (所有人持 mesh token 即 boss, 向后兼容)。
由 station_controller 启动时注入 `configure_users`; 中间件按角色
分级授权 (见 02-station-core), auth-token 端点多用户模式下仅 boss
身份下发 mesh_token。

**严格/多用户模式下 Worker 接入**：Worker 注册和心跳携带已有 mesh token，优先复用进程出站凭据，否则读取本机配置、环境变量或 `~/.lan_mesh/mesh_token`。
首次接入前需由管理员将 Secretary 的共享 mesh token 安全配置到 Worker；不会为接入自动生成新 token。
无凭据或凭据不匹配时，受保护的注册/心跳返回 401，不会绕过鉴权或自动领取 token。
`auth_enabled=false` 时动态新增首个用户也会启用 Station 出站 mesh 凭据，无需重启。

## logger.py — 结构化日志

统一格式 `[时间] [级别] [模块] 消息`，控制台 + 文件双输出，
文件自动轮转（5MB × 3 备份）。环境变量 `LAN_MESH_LOG_LEVEL` /
`LAN_MESH_LOG_FILE` 可调。接口: `get_logger(name)`。

## event_bus.py — 事件总线（M5）

进程内发布/订阅：后台线程（资源记账/R7 预警等）发布事件，station_api
启动时装配 sink（经 asyncio 事件循环线程安全广播到 /ws 客户端），
替代纯 HTTP 轮询的实时感知。

**事件结构**: `{"type": <event_type>, "data": {...}, "ts": unix秒}`
**首版事件**: usage_reported / resource_alert / resource_config / host_event
**线程安全**: publish 可从任意线程调用；sink 投递由 asyncio loop 兜底。

## error_tracker.py — 错误聚合追踪（F1.4）

捕获聚合异常（按模块/类型分组）、统计 API（频率/最近时间/影响模块）、
错误率告警。实现: 内存环形缓冲 + 定期落盘 SQLite。支持装饰器
`@error_tracker.track("station")`。

**闭环接线** (iter-44): 新增全局事件回调 `set_event_callback` (每条
capture 触发, 异常隔离) 与突发告警冷却去重 (同模块两次告警最小间隔
= 告警窗口, `_last_alert_at` 按模块独立, `clear()` 同重置)；
`station_controller.start()` 装配: 事件回调 → event_bus `error_captured`
(WS 实时刷面板), 突发告警 → event_bus `error_burst` + Bot 推送。

**自愈诊断** (iter-46, F4.2 首层): 模块级 `DIAGNOSIS_RULES` 模式规则表
(超时/连接/认证/限流/上游5xx 五类, 各带建议文案与动作标识) +
`diagnose(window_records)` 方法: 缓冲错误小写子串匹配, 首命中归属防重复
计数, findings 命中数降序 (命中数/影响模块/最近时间/样例/建议),
未命中计入 `unmatched`; window 夹取 1~500。

**落盘持久化** (iter-47): `set_persist_callback` 第三回调 — 每条 capture
触发 `callback(record_dict)` (异常隔离, 落盘失败不影响捕获); 由
`station_controller.start()` 装配 → Database `error_log` 表 (v6 迁移,
容量修剪保留最近 2000 行), 补齐 docstring 声称的「落盘 SQLite」能力,
重启不再丢失诊断历史。

**历史诊断扩展** (iter-48): 规则匹配逻辑抽为模块级纯函数
`diagnose_records(records)` (无状态, 首命中归属/降序/未命中计数规则不变),
实例方法 `diagnose()` 复用之; 端点 `source=history` 时对 `error_log`
落盘记录执行同一诊断, 重启后缓冲空仍可分析历史错误。

**自愈动作执行** (iter-49, 修复环节): 诊断建议的 action 标识接入执行器 —
`station_controller.run_heal_action()` 注册安全动作; 未注册动作 (如 `retry_or_switch`)
返回 `manual_required` 不自动执行破坏性操作; 每次执行落盘 `heal_log` 表
(Database v7 迁移, 容量修剪 500 行) 并广播 `heal_action` 事件,
完成「检测→诊断→修复」闭环的可审计修复环节。

**自愈写动作升级** (iter-60, F4.2 全自动闭环): 只读动作
(`check_peer` UDP 探测 / `probe_balances` 余额探测) 之外新增两个真实
修复写动作 — `rotate_key` (auth 类错误: 探测各池密钥, 命中
401/403/unauthorized/invalid 的池经 `set_pool_status_global` 置
`paused` 路由剔除) / `switch_pool` (rate_limit 类错误: 探测余额,
balance≤0 池由 probe 自动置 `exhausted`, 核对可用池数, 全耗尽
升级 `failed` 提示人工充值)；heal 端点不再映射为 probe_balances
直接透传执行。

**自动自愈守护** (iter-50, 自动化环节): `_auto_heal_loop()` 守护线程按
`observability.auto_heal_interval` (最小 30s) 周期调用 `_auto_heal_once()` —
诊断缓冲后仅对 `_AUTO_HEAL_ACTIONS` 安全动作 (check_peer/rotate_key/switch_pool)
自动执行 (复用 run_heal_action), 同类别冷却期 (`auto_heal_cooldown`) 内跳过
防执行风暴, 需人工动作计入 `skipped_manual`; 默认关 (`auto_heal_enabled=false`),
守护/扫描/执行全链异常隔离 (no-op + warning); 状态经 `get_auto_heal_status()`
暴露 (开关/周期/冷却/累计轮次/最近动作)。

**写动作护栏** (iter-60, F4.2 全自动闭环): `_AUTO_HEAL_WRITE_ACTIONS`
(rotate_key/switch_pool) 附加双重护栏 — 每日配额
(`auto_heal_daily_limit`, 超限计入 `skipped_quota`) 与连续失败熔断
(同类别连续 2 次执行失败 → 计入 `skipped_fused` 停止自动执行, 待
人工介入)；熔断在错误消失 (该类别不再出现在本轮 findings) 后自动
复位; 护栏状态经 `get_auto_heal_status()` 扩展暴露 (daily_limit/
daily_counts/fused, 内存态跨重启重置)。

## host_rating.py — 主机评级

CPU/内存/磁盘综合得分（0~100）→ S/A/B/C/D 五级 + 可读摘要。
用于 Station Director 资源池筛选与项目规划按难度匹配主机。

## preflight.py — 启动自检

12 项前置检查（Python 版本/依赖/配置/目录/端口/网络/DB/Web UI 模板/
Web UI SPA/CLI Agent 后端），打印检查报告，失败即终止启动（CLI Agent
检测非致命）。iter-56 起新增 `_check_spa_bundle`（仅 secretary 角色）:
检查 `web/static/spa/index.html` 构建产物，缺失仅提示不阻断
（旧版仪表盘不受影响）。

## api.py — Worker 路由装配层 (iter-31 拆分后)

**职责**: 装配入口 — 原 275 行 `create_worker_router` 工厂函数按端点域
拆为 3 个子模块，本文件仅负责 `include_router` 装配（工厂签名与
路由集合/注册顺序不变，worker.py 与 station_controller 的既有导入
路径不变）。

**拆分结构** (路由函数名/端点路径/行为逐字保留):
| 模块 | 职责 |
|---|---|
| worker_routes_basic.py | 本机信息 (/info)/共享文件 (/shared*)/任务执行 (/tasks/execute, /agents/cli-status) |
| worker_routes_pm.py | 角色管理 (/role/*)/PM 生命周期/子 Agent 管理 (/pm/*) |
| worker_routes_p2p.py | 主机间 P2P 消息接收 (/api/p2p/receive) |

**使用方**: Worker 独立进程 (worker.py 全量装配) 与 Station 内嵌
Worker (station_controller 仅传 collect_info_fn/shared_folder，
缺依赖端点自动 503/降级)。工厂签名带完整类型标注 (iter-31 P2)。

历史说明: 早期 Secretary API (register/heartbeat/hosts) 已随
secretary.py 删除 (P3)，Secretary 端路由由 station_routes_* 承担。

## YomkServerPy 2.6.16 迁移（2026-12-14）

上游 `python` 分支固定在 `9a2589a`，完整提交与许可见 [UPSTREAM.md](../../../lan_mesh/_vendor/yomk/UPSTREAM.md)。

1. 批 1 删除旧单文件版本，将 131 个文件引入 `lan_mesh/_vendor/yomk/`，改写 132 处导入前缀（130 条导入和 2 处注释示例），补齐顶层 `__init__.py`。上游已无 `logging.basicConfig` 调用，旧日志补丁不再需要。
2. 批 2 将 `ServiceCall(YomkMsg)` 接入消息协议，以 `Response` 和 `ResStatus` 表示调用结果。`describe()` 从 `/YomkServerInfo/all` 返回的 `ServiceInfoList.items` 读取服务列表，服务图同步适配 `PythonObserver`。本批定向回归 45 passed，`sync_docs` 通过（331 条目）。
3. 批 3 同步四份官方技能文件、工作站开发约定和设计文档，在 wheel 包数据中纳入各子包的 `*.pyi` 与 `py.typed`。

## iter-104：YomkServerPy 运行时与适配边界

当时引入旧单文件 YomkServerPy 版本（[已由 2.6.16 替换](#yomkserverpy-2616-迁移2026-12-14)）。依赖 readerwriterlock==1.0.9。
ServiceRuntime 为每个应用创建独立 YomkServer，启动 Context 与 ServerInfo，
显式注册业务操作、提供拓扑内省与幂等关闭；路由 shutdown 释放运行时，
app.state.services 和 controller.services 提供相同实例。

service_http 保留 FastAPI 校验并翻译 ServiceError，service_context 注入 Station
组件和广播适配器。服务本身不依赖 FastAPI/路由模块。异步操作必须调用
`await services.request(...)`，由适配器 await 上游 request 返回的协程；
同步操作放在线程池中执行。不要直接将协程 handler 交给上游 async_request。
框架门面全局单例、已有 EventBus、已有 StationState 未混用，避免双状态源。

## iter-105：并发装配与同步请求

ServiceRuntime.ensure 在同一锁内完成查找与注册，get_service_runtime 保护首次创建；
同步控制器兼容方法使用 request_sync，异步 handler 被明确拒绝，不再可能误丢协程。
异步 HTTP 继续通过 await runtime.request 将同步服务交给线程池。
TaskSchedulingService.deinit 唤醒并停止队列等待线程，避免关闭后的等待器再启动任务。
业务服务的互斥与 retiring 状态见[PM 第二阶段设计](../02-station-core/pm-service-phase2.md)。

## iter-111：Yomk迁移本机验收

统一产品版本和依赖来源，隔离wheel验收；真实双节点环境不可用，待用户放行条件。详见[完整评估](../yomk-refactor-assessment.md)。实机联调尚待用户提供环境。

## B1f：内部 HTTP 凭据与 strict 入口（2026-11-25）

`api_guard_middleware` 的身份校验和限流信任桶共用
`_mesh_auth_enabled or bootstrap_identity_required()`，等价于节点认证开启、
存在用户或 `bootstrap_mode == "strict"`。公开路径仍由 `is_public_path` 判断，
身份仍由 `resolve_request_identity` 统一解析；strict 在节点认证关闭且无用户时
也拒绝匿名/错误 Bearer 的注册、心跳和业务写入。有效 mesh token 可作为 boss 身份。

内部 HTTP 调用使用 `http_retry.http_*` 自动合并进程凭据，或显式传入
`auth_headers()`。Worker 的注册、心跳、Agent Card 注册和技能下载统一调用
`_secretary_auth_headers()`，只使用现有进程/状态/配置/环境/文件凭据，
缺失凭据不生成新 token。进程凭据同时回填 Worker 状态，供后续用量上报使用。

Station 在 strict 启动时初始化出站凭据，收敛成功后保留出站 token，
401/403 保留原值；联邦探测发送已有凭据，不再受本机入站认证开关限制。
用量 HTTP 上报优先使用显式报告 token，缺省回退进程凭据。
完整调用矩阵、模式边界及验证结果见
[B1f 鉴权审计](../../reference/b1f-auth-audit.md)。

## 变更记录

| 日期 | 迭代 | 摘要 |
|---|---|---|
| 2026-10-25 | iter-111 | 统一产品版本和依赖来源，隔离wheel验收；真实双节点环境不可用，待用户放行条件 |
| 2026-10-25 | iter-105 | 运行时并发首次装配、ensure与request_sync；关闭队列等待器 |
| 2026-10-25 | iter-104 | 接入旧单文件 YomkServerPy 版本（[已由 2.6.16 替换](#yomkserverpy-2616-迁移2026-12-14)）、每应用独立运行时、async 桥接、内省及生命周期 |
| 2026-08-29 | iter-60 | F4.2 全自动闭环: rotate_key/switch_pool 升级真实修复写动作 (失效池 paused/耗尽池 exhausted 经 set_pool_status_global 路由剔除, heal 端点透传) + 写动作每日配额 (auto_heal_daily_limit 默认 3) / 连续失败熔断 (错误消失自动复位) + get_auto_heal_status 扩展 |
| 2026-08-29 | iter-57 | 并发压力验证 (补强#5): ObservabilityConfig 增 api_rate_limit/api_rate_limit_trusted 限流双桶字段 (120/1000, ≤0 禁用); station_routes_common 限流器双桶 + 阈值变化清桶 + /api/health 补登白名单 |
| 2026-08-29 | iter-58 | 多用户权限 (补强#6 F5.2): SecurityConfig 增 users 字段 (UserAccount: name/role/token, 空表 = 关闭多用户); station_routes_common 增 configure_users/resolve_role/users_configured/list_users_public + 中间件角色分层 + auth-token 收紧 (仅 boss 获 mesh_token) |
| 2026-08-28 | iter-54 | 日志容量修剪 (补强#2): ObservabilityConfig 增 log_retention_days/log_prune_interval_hours/log_vacuum 三字段 (默认 30 天/24h/开, ≤0 禁用) |
| 2026-08-27 | iter-43 | config.py 新增 ObservabilityConfig 段 (停滞检查周期/阈值配置化, 缺省回退默认) |
| 2026-08-27 | iter-44 | error_tracker 闭环接线: 全局事件回调 (每条捕获触发) + 突发告警冷却去重 (按模块独立) |
| 2026-08-27 | iter-46 | error_tracker 自愈诊断: DIAGNOSIS_RULES 模式规则表 + diagnose() 分组建议 (F4.2 首层) |
| 2026-08-27 | iter-47 | error_tracker 落盘持久化: set_persist_callback 第三回调 (异常隔离, 每条捕获触发) → database error_log 表, 重启不丢诊断历史 |
| 2026-08-27 | iter-48 | 诊断规则抽取模块级纯函数 diagnose_records (实例 diagnose 复用), 支持历史落盘记录诊断双源 |
| 2026-08-27 | iter-49 | F4.2 修复环节: run_heal_action 自愈动作执行器 (安全只读动作注册制 + 未注册返回 manual_required), 执行记录落盘 heal_log (v7 迁移) + heal_action 事件广播 |
| 2026-08-28 | iter-50 | F4.2 自动化环节: _auto_heal_loop 守护线程 + _auto_heal_once 单轮扫描 (安全动作集自动执行 + 同类别冷却去重 + 需人工跳过计数), config.yaml observability.auto_heal_* 驱动 (默认关), get_auto_heal_status 状态暴露 |
| 2026-08-16 | iter-31 | api.py 按端点域拆分 (275 行工厂 → 装配层 + worker_routes_basic/pm/p2p 三模块; 路由集合/顺序/行为不变) + 工厂签名类型标注补齐 |
| 2026-08-16 | iter-27 后 | 初建 |

### 2026-11-12 Linux推送脚本兼容

`sync_push.ps1` 使用 `Join-Path` 定位版本同步脚本，支持 Windows PowerShell 与 Linux pwsh。Python版本同步返回非零状态时立即停止，防止带过期版本信息推送；目标仍为Gitee master和GitHub CN。

两个远端独立尝试；单端认证/网络失败时仍尝试另一个，最终以非零状态列出失败目标，不把部分成功报告为全部同步。解决认证后重跑同一脚本即可。

2026-11-13：增加显式 `-SkipGitee` 开关以支持用户暂停 Gitee。启用后不调用该远端，
成功提示仅列出 GitHub；默认仍同步双库，可与 `-WithEN` 组合。版本同步失败仍在所有推送前终止。
