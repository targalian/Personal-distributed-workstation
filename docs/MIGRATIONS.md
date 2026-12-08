# 数据库迁移号登记表

> 任何 schema 变更先在本表认领号，再改 `lan_mesh/database.py` 的 `SCHEMA_VERSION`。
> 当前 `SCHEMA_VERSION = 21`；B1-bots 与 B2 属于同一发布批次。
> 2026-11-27 取消 B4/B6/B7 的未实现预留号，实现时取下一个连续号，不固定为 v24/v25/v26。v20 从未发布，本次调整不构成已发布迁移号复用。

## 规则

1. **一号一主**：每个号只有一个归属批次/提交，禁止两个批次共用同一个号。
2. **只增不复用**：号只增不减，已认领的号即使批次取消也不回收；删除迁移函数等于删除升级路径，禁止。
3. **发布对齐**：发布时 `SCHEMA_VERSION` 必须等于本表最大「已发布 / 本次发布」号，`reserved` 不算已发布。
4. **不预占号**：未实现的批次不占号，实现当天取下一个连续号；并排期时按实现顺序串行，或把两批合并成一个迁移只留一个号（合并须在本表写清）；预占号会制造断号，导致 `_run_migrations` 中止升级。
5. **可回滚验证**：任何新迁移必须被 `tests/test_database_upgrade.py` 覆盖（失败回滚、缺迁移中止、旧库升级快照）。

`pm_id=''` 是本机作用域哨兵值，真实 PM 不得使用空串。

## 登记表

| 号 | 归属 | 内容 | 状态 | 备注 |
|---|---|---|---|---|
| 1 | 历史 | `tasks.project_id`、`tasks.pm_agent_id` | 已发布 | v0.41.12 前 |
| 2 | 历史 | 历史索引/回填（见 `_migration_v2`） | 已发布 | — |
| 3 | 历史 | `idx_resource_usage_task` 等索引 | 已发布 | — |
| 4 | 历史 | 历史列/回填（见 `_migration_v4`） | 已发布 | — |
| 5 | 历史 | `llm_call_log` | 已发布 | — |
| 6 | 历史 | `error_log` | 已发布 | — |
| 7 | 历史 | `heal_log` | 已发布 | — |
| 8 | 历史 | `skills.origin` | 已发布 | — |
| 9 | 历史 | `users` | 已发布 | — |
| 10 | 历史 | 历史列/回填（见 `_migration_v10`） | 已发布 | — |
| 11 | 历史 | `workstation_optimization_items` | 已发布 | — |
| 12 | 历史 | 历史列/回填（见 `_migration_v12`） | 已发布 | — |
| 13 | 历史 | `mesh_delivery_outbox`、`mesh_delivery_inbox`、`mesh_task_executions`、`mesh_delivery_pm_state` | 已发布 | — |
| 14 | 历史 | `context_streams`、`context_messages`、`context_memories`、`context_memory_revisions` | 已发布 | — |
| 15 | 历史 | `usage_call_details` | 已发布 | — |
| 16 | 历史 | `collaboration_takeovers`、`collaboration_notices` | 已发布 | — |
| 17 | 历史 | `periodic_schedules`、`periodic_runs`、`periodic_submissions`、`im_reply_outbox`、`im_bindings`、`im_inbox` | 已发布 | — |
| 18 | 历史 | `private_restore_jobs` | 已发布 | 0.41.12 发布版 |
| **19** | **B1-bots Bot 实体与状态机** | `bots` 表 + `idx_bots_task`、`idx_bots_parent` | **本次发布** | `bot_registry.migrate_bots`；**B4 不得使用 v19** |
| 20 | B2 Bot 命名与寻址 | bots.previous_name 列 + uq_bots_owner_name 唯一索引 | 本次发布 | 迁移函数 bot_registry.migrate_bot_names；含确定性去重（(created_at, rowid) 双键、幂等） |
| 21 | B4 审批 seam | `approval_audit` 表（仅新增） | 本次发布 | `approval.migrate_approval`；询问与裁决分行 |
| ≥22 | 未认领 | — | free | 实现时取下一个连续号；未实现不预占 |

## B2 实现与交接（基线 810eec7）

- 创建者是 `bots.pm_id`；列为 `NOT NULL DEFAULT ''`。**空串保留给本机作用域，任何真实 PM 不得使用空串**；本批不支持跨作用域寻址。
- 名称为 1–64 位、匹配 `^[a-z0-9]+(-[a-z0-9]+)*$`，`lead` 保留给根。同作用域名称唯一，且创建第二个根返回 409。迁移仅去重名称，不修复历史多根、非法名称或父子关系；异常层级在寻址时报告 409。
- v20 按 `(pm_id, name)` 分组，用 `(created_at, rowid)` 保留最早行；重复行使用未占用的 `-2`、`-3` 等后缀。仅更新 `name`，不删行、不修改其他字段、不填 `previous_name`。重复调用后行数、完整行快照及 `total_changes` 均不变；DDL 与数据可由调用者统一回滚。
- 路径读时计算，不落库；根路径为 `lead`，相对路径从根开始。上溯最多 16 个 Bot，环、断链或跨作用域父链返回「Bot 层级异常」。改名会自动改变所有后代的当前路径。
- `GET /api/bots/resolve?name=lead/a&pm_id=` 返回 `{"bot": {...}, "path": "lead/a"}`；注册表 `resolve` 返回 `bot_id` 或 `None`。静态 resolve 路由先于 Bot ID 路由注册。
- `PATCH /api/bots/{bot_id}` 请求 `{"name": "b2"}`，路由内要求 `Authorization` 以 `Bearer ` 开头，并经 `resolve_request_identity` 确认为 boss；无身份 401、非 boss 403、名称冲突 409、格式错误 422、不存在 404。未加入任何公开集合。
- **约束 c 已按方案落地，未退回纯 404**：保存最近一次 `previous_name`，旧路径最后一段匹配且当前父路径一致时，返回 404「Bot 已改名，新路径为 lead/b2」。只保留最近一次改名；连续两次改名后，更早旧路径返回普通 404。祖先旧名称不参与整条路径别名解析；被其他 Bot 重新占用的名称优先解析到当前 Bot。
- B2 修复单已接入 `database.py` 的 v20 迁移，并适配 `tests/test_bots.py` 的合法名称、作用域及 schema 断言；不放宽 B2 规则。

## 认领流程

1. 实现当天在「登记表」里把下一个连续号写成新行，填归属批次、内容、实际实现状态；未实现批次不登记预留号。
2. 更新 `SCHEMA_VERSION` 到该号，并加对应 `_migration_vN`（签名 `(conn) -> None`，内部不得自己 commit）。
3. 补 `tests/test_database_upgrade.py`：旧库升级到新号、失败回滚、缺迁移中止三类至少各一例。
4. 发布时把状态改为「已发布」，并在 `docs/schema-upgrades.md` 记录快照路径与回滚方式。
5. 若批次取消：把该号标 `cancelled`（保留行，不复用）。

## 与代码的对应

- 迁移函数表：`lan_mesh/database.py` 的 `_MIGRATIONS`；
- 版本常量：`lan_mesh/database.py` 的 `SCHEMA_VERSION`；
- 升级机制与失败回滚：`lan_mesh/schema_upgrade.py`；
- 升级文档：`docs/schema-upgrades.md`。
