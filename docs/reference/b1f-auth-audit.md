# B1f 内部 HTTP 与入口鉴权审计

基线：`d79cee0`；日期：2026-11-25。仅本地修复和验证，不提交、不推送，
不修改 VERSION.json、AGENT_LOCKS.md、loop_status.json。

## A：内部 HTTP 调用清单

对 `lan_mesh/**/*.py` 做文本搜索与 AST 调用检查，并检查线程池包装、
requests 别名及凭据初始化/收敛。下表覆盖 42 个内部 HTTP 调用点；
同一 URL 的不同调用点分别计数。H 表示 `http_retry.http_*` 自动合并进程 Bearer，
E 表示显式 `auth_headers()`，W 表示 Worker 现有凭据解析器。
这些调用在对端启用 strict/用户认证时都必须携带对端接受的既有凭据；
本次没有增加匿名放行路径。

| 调用模块（调用点数） | 方法与目标 | 凭据路径及结论 |
|---|---|---|
| worker.py（4） | POST /api/register、/api/heartbeat、/api/agents/register；GET /api/station/skills/download | W；补齐 Card 与下载的请求头，Card 超时统一 10s |
| station_secretary.py（1） | GET /api/station/bootstrap-token | H；收敛成功后不因本机关闭认证清空出站凭据；401/403 保留原值 |
| station_sync_service.py（4） | GET /api/secrets/fetch（两个调用）；POST /api/secrets/receive、/api/version/upgrade-notice | H；探测、拉取、推送和升级通知均已有凭据合并 |
| station_scheduler.py（2） | POST /api/federation/tasks/forward；GET /api/federation/info | 转发 H；探测 E 并优先本实例 mesh token，移除 auth_enabled 门控 |
| task_scheduling_service.py（1） | POST /role/start-pm | H + E |
| pm_control_service.py（3） | POST /role/pause-pm、/role/cancel-pm、/pm/inject-input | H + E；注入额外保留 X-PM-ID |
| pm_agent.py（9） | POST /api/pm/{id}/snapshot、status（两处）、teams、progress、subtasks、deliver、task-memory；DELETE snapshot | POST 使用 H；DELETE 使用 E |
| pm_dispatcher.py（5） | POST /pm/cancel-subagent、/tasks/execute、/pm/create-subagent、/pm/update-prompt；GET /api/hosts | POST 使用 E；GET 使用 H |
| pm_monitor.py（1） | POST /api/pm/{id}/status | E |
| pm_memory.py（1） | GET /api/tasks/{id}/memory-context | E，禁止重定向 |
| pm_planner.py（2） | POST /api/task-memory/stats；GET /api/projects/{id}/blueprint | H |
| station_local_pm.py（1） | POST /pm/progress-report | E |
| station_routes_basic.py（3） | POST /role/start-secretary、/role/stop-secretary；GET /role/status | 线程池调用，全部 E |
| station_routes_worker.py（2） | POST /api/p2p/receive、/shared | 线程池调用，全部 E |
| mesh_delivery_service.py（1） | POST 已验证的任务/结果 destination | E |
| private_backup_service.py（1） | 通用 request：GET 私有备份状态、POST chunks | E，禁止重定向；上层负责异常隔离 |
| resource_reporting_service.py（1） | POST /api/resources/usage | 显式报告 token 优先，新增 E 回退 |

station_sync.py 是同步服务门面，不直接发 HTTP。secret_sync.py 负责加解密，
无 HTTP。bot_gateway.py、chat_handler.py 本身无内部 HTTP 调用；它们委托
业务服务执行。排除的外部调用包括 Telegram/企微 webhook、模型推理/余额查询、
配置式 MCP HTTP：这些使用各自凭据，不应自动附加 mesh token。
未发现 urllib、httpx、aiohttp 或 Session 隐藏的内部 HTTP 调用。

凭据生命周期另修两点：Station 初始化把 strict 纳入出站凭据条件；
Worker 从进程凭据命中后回填 state.mesh_token，避免注册响应未下发 token 时
后续报告目标缺少 token。初始化仍保留 auto、无用户、auth_disabled 的兼容行为。

## B：入口鉴权边界

公开路径由 `is_public_path()` 决定；受保护路径的 Bearer 校验条件统一为
`mesh_auth_enabled or users_configured() or bootstrap_mode == "strict"`。
限流也使用此条件，防止 strict/无用户/auth_disabled 的匿名请求进入信任桶。

| 模式 | 用户 | 引导白名单 | 普通业务路径 |
|---|---|---|---|
| auto | 无 | 保留历史公开路径 | mesh auth 开启时校验，否则兼容放行 |
| auto | 有 | 必须认证 | 必须认证并检查角色 |
| legacy | 无 | 保留历史公开路径 | mesh auth 开启时校验，否则兼容放行 |
| legacy | 有 | 历史白名单仍公开 | 必须认证并检查角色 |
| strict | 无 | 必须认证，与 mesh auth 开关无关 | 必须认证 |
| strict | 有 | 必须认证并检查角色 | 必须认证并检查角色 |

恒定公开路径（健康检查、前端、auth-token 状态端点等）保持不变。
`/static/` 与 `/spa/` 按目录边界匹配，不放行 `/static-private` 等相似前缀。
auth-token 虽公开，但 strict 或存在用户时匿名返回空角色和空 mesh_token；
bootstrap-token 在 strict 或存在用户时仅向有效 boss 身份返回 token。
legacy 不绕过这两个端点自身的用户身份检查。

`resolve_request_identity()` 先解析用户/节点身份，再独立于 mesh auth 开关
验证非空已配置 mesh token。未知、空或缺失 Bearer 返回 401，viewer 的受限写入
返回 403，有效 mesh token 对应 boss；本轮保持该解析规则不变。

## 验证

- 编译指定核心模块与全部变更模块通过；StationController 导入通过。
- `python -m pytest tests/test_p0_whitelist_a.py tests/test_p1_upgrade_notice.py -q`：136 passed。
- `python -m pytest tests/test_core.py -q -k "worker or register or heartbeat or permissions"`：29 passed，506 deselected。
- `python -m pytest tests/test_web_functionality.py -q`：12 passed，20 条既有 on_event 弃用警告。
- `python -X utf8 -m pytest tests/test_builtin_skills.py tests/test_p0_whitelist_a.py tests/test_p1_upgrade_notice.py -q`：150 passed。
  技能下载原有单测只构造最小 Worker 替身，本轮补入凭据解析器替身并断言请求头。
- `python scripts/sync_docs.py`：315 条目、11 域通过；变更代码未绑定名称扫描与 `git diff --check` 通过。
- 新增 35 个参数化用例：strict 写入与限流、strict Station 初始化、Worker Card/下载
  的七种凭据来源、收敛成功/拒绝保留凭据、联邦请求头、用量报告凭据优先级。

全量回归未通过，未得到完整结束统计：

- 普通 `python -m pytest -q` 在收集 test_mesh_acceptance.py 时失败，
  scripts/mesh_acceptance.py 使用系统 GBK 编码读取 UTF-8 VERSION.json。
- 改用 `python -X utf8 -m pytest -q` 后收集 1503 项，运行至约 86%，
  在 test_scoped_memory.py 长时间没有进展，主动中止；未声称全量成功。
- 已定位的非本轮修改模块失败包括 private_bundle.py 的 Windows `os.fsync()`
  返回 Bad file descriptor、项目工作区在用户目录创建时权限被拒、
  技能目录测试将 Windows 反斜杠路径与固定正斜杠字符串比较，以及验收子进程
  未继承 `-X utf8` 再次出现 GBK 解码错误。产物、记忆备份等测试也有失败。
  未对这些模块进行修复，未做完整基线对照，不能把所有失败统一判定为环境问题。
- 全量最初还记录了旧技能下载替身缺少 mesh_token 的失败；该测试已适配且
  上述 150 项组合重跑通过。全量运行所加载的旧版本结果未被冒充为最终通过结果。

本次验证使用进程内 HTTP 测试与 mock 网络边界，未进行物理多机联调。
strict 或多用户部署仍要求管理员预置同一可信凭据；缺失/错误凭据不自动生成、
不通过匿名下载获取，也不触发自动轮换。
