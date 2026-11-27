# 发布说明（待推送批次，2026-11-26）

状态：**未推送**。本文件随推送批次一起发布；推送前必须满足：
① F1 与 V1 已编译验证（`cargo test` 10 passed）；② 推前全量评审通过。

## 安全项：V1（原 P0，已修复并验证）

### V1. 局域网共享密码比较存在时序侧信道（quicklan / Tauri，已验证）

- **位置**：`quicklan-main/src-tauri/src/library.rs:1110` `password_matches()`
- **攻击路径**：局域网对端请求下载 → `transfer.rs:453` 调 `shared_content()` → `verify_share_password()`
  → `password_matches()`。`legacy` 分支 `input == stored` 对**明文**口令按字节短路比较，可泄露前缀；
  哈希分支（`sha256:...`）的普通 `==` 只泄露哈希前缀，难以利用。
- **当前状态（2026-11-27）**：**已修复并验证**（`e5092b9`）。`constant_time_eq` 恒定时间比较、
  `merge_manifest` 拒绝非 `sha256:` 口令、3 条单元测试；MSVC 工具链下 `cargo test` **10 passed / 0 failed**，
  V1 三条全绿。GNU 路线曾卡在 rustc 调用 `dlltool` 的 `CreateProcess`，已改用 MSVC 完成验证。
- **修法**：恒定时间比较 + 清单明文拦截已做；明文回退的彻底移除需迁移旧行，留待后续。
- **优先级**：工具链到位后第一单、排在 F1 之前——已按此顺序完成。
- **触发面**：本地写路径自初始提交起全部存哈希；只有远端清单可携带明文口令（`merge_manifest` 原样复制），
  实际暴露面接近零，但仍按安全项管理。

## 本批次其它安全修复

C1（bootstrap-token 仅 boss 可获）、E1/E2（前端 XSS）、E11（升级端点鉴权 + 去重）、
C5（子任务绑定校验）、**B1-auth 系列**（即 `B1`/`B1b`～`B1k`：白名单分级、WS 握手要求身份、`auth_required`、匿名用户名单隐藏、
API Key 恒定时间比较；与路线图的 B1-bots 无关）、F1（共享清单接管，**已编译验证**）、V1（共享密码恒时比较，**已编译验证**）等，
详见提交历史与 `docs/reference/` 下的 B1f/B1g/B1i 审计表。
