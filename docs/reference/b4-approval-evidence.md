# B4 审批 seam 交接证据

2026-12-08，分支 `cn-import-en`，审批前基线 `2a51433`（0.41.18）。
本单未改 VERSION.json、loop_status.json、AGENT_LOCKS.md；未提交、未推送、未部署。
本记录代替本单明确禁止修改的状态文件提供跨 Agent 交接信息。

## 实现与验证

- `approval.py` 实现策略解析、逐次读取 env、一次性应答、超时拒绝和摘要审计。
- `ToolExecutionService` 为中央闸门，拒绝时 handler 不执行。
- v21 仅新增 `approval_audit`；已更新精确 schema 契约快照及受影响版本断言。
- `tests/test_approval.py` 24 项：默认 off、never、ask 无应答者、一次允许后重问、
  异常/畸形应答者、超时/迟到允许、坏超时配置、审计失败、配置优先级、
  ask→off 同一调用恢复、运行时 task/subtask 归因及三条真实执行链。
- `tests/test_database_upgrade.py` 新增 v21 缺迁移与 DDL 后失败两项原子回滚，
  校验旧数据、版本及完整快照不变；专项另验证 v20→v21、迁移幂等及事务回滚。

验证命令（没有跑全量 pytest）：

```powershell
python -m pytest -q tests/test_approval.py tests/test_database_upgrade.py tests/test_repositories.py tests/test_bot_naming.py tests/test_bots.py
# 89 passed / 4.42s，Windows / Python 3.11.2
python -m pytest -q tests/test_approval.py::test_real_paths_before_after_timings -s --log-cli-level=CRITICAL
# 1 passed / 1.20s，B4_TIMINGS 输出见下表
```

已通过任务书指定九模块、所有修改 Python 文件的 py_compile，以及 StationController 导入。
最终复跑同一专项集合为 89 passed / 5.59s；`sync_docs.py --write` 后校验 PASS
（329 条目、11 域），`git diff --check` 通过。
导入在未重定向日志时提示用户目录日志文件无写权限，导入本身成功；pytest 日志隔离到临时目录。
测试构造 `RuntimeReactService(None, runtime)` 会打印 vendor `server is null`，该测试直接调用
codec 方法，不通过这个实例的 server 分发；真实 ToolRegistry 与 Worker runtime 分发均完成。

## 加闸前后耗时

比较 `git show 2a51433:lan_mesh/tool_execution_service.py` 原始中央实现与当前实现，
两者经过同一真实 Registry/component 调度。每条路径预热一轮，然后交替测量 5 轮，
记录中位数；`off` 模式，单位毫秒。数字是本机回归证据，不是吞吐 SLA。

| 路径 | 加闸前 | 加闸后 |
|---|---:|---:|
| 模型工具 codec：RuntimeReactService._execute_tool → Registry → file_read | 0.1508 | 0.1723 |
| 本地命令：Registry → shell_exec → 实际 echo 子进程 | 11.6969 | 11.6106 |
| Worker 分发：HTTP /tasks/execute → AgentRuntime.execute → ReAct → Registry → file_read | 46.3442 | 46.1639 |

codec 增加约 0.0215ms，其他路径差异处于本次测量噪声范围。
每次调用均断言实际文件内容/命令输出/Worker 返回的工具执行步骤，避免空跑。
计时用例固定读取审批前提交，后续运行需保留该 git 对象。

## 未实测边界与替代证据

物理双机网络分发、在线模型、B5 应答 HTTP 接口未测：本单没有部署或在线模型配置，
B5 接口尚未交付。替代证据为 TestClient 实际执行 Worker HTTP 路由与线程池分发，
受控模型消息驱动完整 runtime/ReAct/Registry/真实文件 handler；模型网络响应被替换，
执行路径未替换。物理双机与在线模型由交付方后续补跑并留证，不能据此宣布线上验收完成。

`ask` 只能在 B5 交付 `POST /api/approvals` 后启用。B4 无生产应答者；
紧急恢复设置 `LAN_MESH_APPROVAL_MODE=off`，下一次同一 registry 调用立即通过。
不在本单更改 Worker 默认策略、增加依赖或发布版本。
