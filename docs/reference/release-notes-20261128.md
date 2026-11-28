# 发布说明 0.41.16（2026-11-28）

版本：`0.41.16` ｜ 真源：GitHub `targalian/Personal-distributed-workstation` 的 `CN` 分支
远端 HEAD（发布时）：`346de9d` ｜ 本版引入提交：`c4e59ed`

## 本版内容

1. **B1-bots：Bot 实体与状态机（schema v19）**
   - `bots` 表（`bot_id/root_task_id/pm_id/parent_bot_id/name/state/close_reason/approval_policy/created_at/updated_at`）+ `idx_bots_task`、`idx_bots_parent`；
   - `BotRegistry` 七方法；状态迁移用**条件 UPDATE + rowcount**，并发 `start` 恰好一个赢家；
   - 端点：`POST /api/bots`、`GET /api/bots`、`GET /api/bots/{id}`、`POST /api/bots/{id}/close`（只走既有认证中间件，未新增公开路径）。

2. **B2：命名与寻址（schema v20）**
   - `bots.previous_name` 列 + 唯一索引 `uq_bots_owner_name(pm_id, name)`；
   - 迁移内**确定性去重**：保留最早 `(created_at, rowid)`，其余改 `-2/-3` 后缀，**不删行、可重入**（连跑两次第二遍 no-op）；
   - 名称规则：1–64 位 kebab、`lead` 保留给根；同作用域唯一、根唯一（重复 → 409）；
   - 路径寻址：根 `lead`，后代 `父名/子名`（读时计算，深度上限 16，成环/跨作用域 → 409）；
   - `GET /api/bots/resolve`（绝对/相对路径）；`PATCH /api/bots/{id}` 仅 boss 可改名，旧路径 404 会带「Bot 已改名，新路径为 X」（只保留最近一次改名）。

3. **迁移编号规则变更**：取消「预留号」——未实现的批次不占号，实现当天取下一个连续号（预占号会制造断号，`_run_migrations` 会中止升级）。

## 升级须知

- 升级后**重启 Station/Worker**；库会自动从 v19 升到 v20（迁移前自动快照，失败回滚，缺迁移中止）。
- `pm_id=''` 是**本机作用域哨兵值**，真实 PM 不得使用空串。
- 本版**不含** Worker 入站认证（R3，仍待拍板）。

## 发布后修复

- `346de9d`：`VERSION.json` 曾被写成带 UTF-8 BOM，导致 `scripts/mesh_acceptance.py` 读取时 `JSONDecodeError`、测试收集中断；已去掉 BOM，测试收集恢复（1646 条）。

## 已验证 / 未验证

- 已验证：全量 `22 failed / 1621 passed / 3 skipped`（22 条为既有环境失败面，与基线一致）；`SCHEMA_VERSION=20`、`bots.previous_name`、`uq_bots_owner_name`（unique）在线；v19→v20 升级用例通过。
- 已验证（2026-11-28 真实进程回归）：Station 启动、`/health` 200、匿名 `auth-token` 自门控（`role=""`、`auth_required=true`）、boss 取角色、boss `/ws` 握手并收到 `hosts` 帧、匿名 `/api/bots` 401、建根/建子/重名 409、`resolve lead/research` 命中、根改名 409、子改名后旧路径 404 带新路径、viewer 读 200 / 改名 403。
- **两条观测（非本版回归）**：
  1. `/health` 只返回 `status/uptime/components/workload/resources`，**不含 `version`**（设计如此，版本请看 `VERSION.json` / 包元数据）；
  2. 匿名 `/ws` 在真实 uvicorn 下是**握手 HTTP 403**（Starlette 对「accept 前 close」的处理），而 TestClient 侧断言的是 `4401` —— 契约与真实传输存在差异，记入下一轮审计。
