# 发布说明 0.41.17（2026-11-30）

版本：`0.41.17` ｜ 真源：GitHub `targalian/Personal-distributed-workstation` 的 `CN` 分支
本版引入提交：`f9542f2`（B3）｜ 版本号提交：`d7dd022` ｜ 无 schema 变更（仍为 v20）

## 本版内容

**B3：Bot 冷恢复与直接子结算**

1. **冷恢复 `BotRegistry.recover()`**：Station 启动时把库里遗留的 `running` 逐行回落到 `idle`；
   单行失败打 `[Bot] WARN 冷恢复失败 bot_id=...` 后继续，不静默吞；**只改状态、不删行**，幂等。
2. **启动接线**：`startup_event` 里调用 `recover()`，整段 `try/except`——恢复失败不阻断 Station 启动。
3. **直接子结算顺序**：`finish`/`close` 在同一个 `BEGIN IMMEDIATE` 事务内检查**直接子**；
   有直接子 `running` 时抛 `BotConflict`，HTTP 层返回 **409「子 Bot 未结算」**，父状态不变。
   只校验直接子，**不做递归**（孙 Bot 在跑、直接子空闲时父照常收尾）。

## 升级须知

- **无 schema 变更**，仍是 v20，不需要迁移；
- 升级后重启 Station 即可，启动瞬间会把上次异常退出遗留的 `running` 自动回落 `idle`；
- 本版**不含** A1（匿名 `/ws` 真实传输 403 vs 测试 4401），那是独立审计项，未在 B3 内顺带处理。

## 已验证 / 未验证

- **单测**：`tests/test_bot_recovery.py` 新增 18 条；全量 `22 failed / 1639 passed / 3 skipped`
  （22 条为既有环境失败面，与基线一致，无新面孔）。
- **真实进程回归（2026-11-30 12:01，端口 46099、隔离配置 + 独立 DB）**：**24 项全过**，覆盖三条行为面：
  1. 预置 4 个 Bot（3 个 `running`，含孙层级）后启动 → **行数 4→4 不变**、3 个 `running` 全部回落 `idle`、
     非 `running` 行（根）不动、启动日志出现 `[Bot] 冷恢复: <id> running -> idle` 与
     `[Bot] 启动冷恢复完成: 3 个 running -> idle`；
  2. 再启动一次 → 快照**逐字节相同**（幂等），且没有冷恢复汇总行（无 `running` 可恢复）；
  3. 直接子 `running` 时 `POST /api/bots/{父}/close` → **409**，`detail` 精确为「子 Bot 未结算」，
     父仍 `idle`、子仍 `running`；
  4. 直接子回落 `idle`、孙 `running` 时父 `close` → **200**，父 `closed` 且带 `close_reason`，孙仍 `running`；
  5. 反向再验：直接子 `close` 遇自己的直接子（孙）`running` → **409**（同一规则逐层成立）；
  6. 收尾行数 6→6（4 预置 + 2 新建），全程无行被删除。
- **未验证**：多机并发下的冷恢复（单进程场景，未做双 Station 同时写同一库）；A1 真实传输语义。

## 观测（非本版回归）

- Station 在 Windows 控制台按系统默认编码（GBK）写 stdout，回归脚本若按 UTF-8 读日志会把中文读成乱码
  （首轮 1 项误报即此原因，改为先 UTF-8 后 GBK 回退后通过）。**日志内容本身正确，不是代码缺陷**；
  以后写日志断言类脚本，一律用「先 UTF-8、失败回退 GBK」的读取方式。
