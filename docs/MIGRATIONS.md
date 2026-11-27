# 数据库迁移号登记表

> 任何 schema 变更先在本表认领号，再改 `lan_mesh/database.py` 的 `SCHEMA_VERSION`。
> 当前 `SCHEMA_VERSION = 19`（与本表最大已发布 / 本次发布号一致）。

## 规则

1. **一号一主**：每个号只有一个归属批次/提交，禁止两个批次共用同一个号。
2. **只增不复用**：号只增不减，已认领的号即使批次取消也不回收；删除迁移函数等于删除升级路径，禁止。
3. **发布对齐**：发布时 `SCHEMA_VERSION` 必须等于本表最大「已发布 / 本次发布」号，`reserved` 不算已发布。
4. **并行顺延**：两批并行时按本表顺延（v20、v21…），或合并成一次迁移只留一个号，合并要在本表写清。
5. **可回滚验证**：任何新迁移必须被 `tests/test_database_upgrade.py` 覆盖（失败回滚、缺迁移中止、旧库升级快照）。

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
| 20 | B4 审批 seam | `approval_audit` 表 + `idx_approval_task` | reserved | 依赖 B1 先合并；v19 已被 B1 占用 |
| 21 | B6 goal | `goals` 表（`bot_id`、`revision`、`objective`、`phase`、`blocked_code`、`blocked_message`、`max_rounds`） | reserved | 未排期前不得占用 |
| 22 | B7 jobs | `job_records` 表（见 B7 接口草图） | reserved | 未排期前不得占用 |
| ≥23 | 未认领 | — | free | 使用前必须先在本表登记 |

## 认领流程

1. 在「登记表」里把目标号写成新行，填归属批次、内容、`reserved`。
2. 更新 `SCHEMA_VERSION` 到该号，并加对应 `_migration_vN`（签名 `(conn) -> None`，内部不得自己 commit）。
3. 补 `tests/test_database_upgrade.py`：旧库升级到新号、失败回滚、缺迁移中止三类至少各一例。
4. 发布时把状态改为「已发布」，并在 `docs/schema-upgrades.md` 记录快照路径与回滚方式。
5. 若批次取消：把该号标 `cancelled`（保留行，不复用）。

## 与代码的对应

- 迁移函数表：`lan_mesh/database.py` 的 `_MIGRATIONS`；
- 版本常量：`lan_mesh/database.py` 的 `SCHEMA_VERSION`；
- 升级机制与失败回滚：`lan_mesh/schema_upgrade.py`；
- 升级文档：`docs/schema-upgrades.md`。
