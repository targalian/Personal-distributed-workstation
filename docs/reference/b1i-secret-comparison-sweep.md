# 密钥/令牌比较方式清扫（B1i）

基线 `1b347e0`；日期 2026-11-26。**只读清扫，不含代码改动**（除已标注的 H5 修复）。
起因：Chief 要求「别只修 API Key 这一处，把同类非常数时间比较全扫一遍（token、密钥、Worker 凭据）」。
扫描范围：`lan_mesh/*.py`、`scripts/*.py`、`quicklan-main/src-tauri/src/*.rs`、`lan_mesh/web/static/*.js`、`webui/src/**`。
方法：`compare_digest` 全量定位 + 对 `token|key|secret|password|credential` 的 `==`/`!=` 逐条读上下文，区分「认证门禁」与「本地状态判断」。

## 结论

- **认证门禁类比较共 6 处，全部已是恒定时间比较**（`secrets.compare_digest` / `hmac.compare_digest`）。
- **未修 1 处**：Tauri 共享目录密码校验（Rust），阻塞原因是本机无 Rust 工具链，随 F1 一起改。
- **不需要 5 处**：都比较本地状态、不构成网络侧认证门禁。
- 另发现 1 条 HTTP 语义问题（不是时序）：`AuthDependency` 对无效 token 返回 **403**，应为 401，排在推送后的小项。

## 一、已是恒定时间（认证门禁）

| # | 位置 | 比较对象 | 现状 | 结论 |
|---|---|---|---|---|
| 1 | `lan_mesh/auth.py:92` `verify_token()` | 任意 token vs 期望 token | `secrets.compare_digest` | **已修**（历史即有） |
| 2 | `lan_mesh/station_api.py:157`（`/ws/worker` 握手） | query token vs mesh token | 非空校验 + `verify_token` | **已修**（B1g；空 expected 一律拒绝） |
| 3 | `lan_mesh/station_routes_common.py:235`（`resolve_role` mesh 分支） | 请求 token vs mesh token | `verify_token` | **已修** |
| 4 | `lan_mesh/station_routes_common.py:240`（`resolve_role` 用户分支） | token 的 SHA-256 哈希 | `secrets.compare_digest`（明文不落内存） | **已修** |
| 5 | `lan_mesh/station_routes_common.py:249`（`resolve_request_identity`） | 请求 token vs 配置的 mesh token | `hmac.compare_digest` | **已修**（B1f） |
| 6 | `lan_mesh/station_routes_common.py:423`（中间件 API Key） | `X-API-Key` / `api_key` vs `_API_KEY` | `hmac.compare_digest` | **已修**（B1h） |
| 7 | `scripts/mesh_acceptance_peer.py:99` | 验收令牌 vs 期望 | `secrets.compare_digest` | **已修**（测试工具；同行的 `X-Lan-Mesh-Run` 是 run id，非密钥，普通 `==` 可接受） |

## 二、未修

| # | 位置 | 比较对象 | 风险 | 修法 | 阻塞 |
|---|---|---|---|---|---|
| U1 | `quicklan-main/src-tauri/src/library.rs:1110` `password_matches()` | 分享密码：`sha256_text(input) == hash`；legacy 分支 `input == stored` | **中低**。哈希分支的普通 `==` 只泄露「哈希前缀匹配」，无法据此反推口令（每次猜测哈希都随机）；**legacy 明文分支是真问题**：`input == stored` 按字节短路，泄露明文前缀。触发面不只是本地命令：`transfer.rs:453` 在对端下载的内容读取路径里也调 `shared_content()` → `verify_share_password()`，即局域网对端可探测。 | 在 Rust 内自实现恒定时间比较（长度先判、逐字节 XOR 折叠，零依赖），或引 `subtle`/`constant_time_eq`；**顺手去掉明文回退**（把旧行迁移为 `sha256:` 或拒绝明文）。 | **本机无 Rust 工具链、无 C/C++ 链接器**，无法编译验收；随 F1 一起改，不单独开单。 |

### U1 触发面复核（2026-11-26）

- 哈希存储从初始提交 `930df50` 就存在（`normalized_password_for_storage`），**本仓库没有写过明文口令的版本**；本地新增/更新分享全部走它。
- 唯一能把非 `sha256:` 值写进 `shares.password` 的路径是 `merge_manifest`（`library.rs:536` 原样复制远端 `share.password_hash`，**未校验格式**）——即「对端清单自己带了明文口令」。
- 结论：legacy 分支**日常不会走到**；能触发的人本来就知道该口令，实际暴露面接近零，优先级可降。cargo 到位时顺手做两件事：合并清单校验/拒绝非 `sha256:` 值；`password_matches` 改恒定时间。

## 三、不需要（非认证门禁）

| # | 位置 | 比较对象 | 为什么不需要 |
|---|---|---|---|
| N1 | `lan_mesh/auth.py:107` `save_mesh_token()` | 已存 token vs 新 token | 写盘去重判断，本地文件、非请求路径 |
| N2 | `lan_mesh/station_secretary.py:332` | 拉取到的 token vs `self._mesh_token` | 收敛后「要不要保存」的判断，非门禁 |
| N3 | `lan_mesh/secret_exchange_service.py:85` | 自愈得到的 token vs 本地 token | 解密重试判断，非门禁 |
| N4 | `lan_mesh/resource_config_service.py:83` | 环境变量当前值 vs 配置里的 `api_key` | 启动时「要不要注入环境变量」的判断，本地配置 |
| N5 | `scripts/mesh_acceptance_peer.py:99` 前半 | `X-Lan-Mesh-Run` vs `run_id` | run id 是随机标识、非密钥，不参与认证 |

## 四、附带发现（非时序）

- `lan_mesh/auth.py:147` `AuthDependency`：无效 token 返回 **403**。按 Chief 定的语义应为 **401**（凭据无效 ≠ 权限不足）。
  引用复核：全仓只有 `auth.py` 模块/类 docstring（第 16/22/126 行，均在文档字符串内）与 `docs/design/01-network-discovery/README.md:62` 提到它，**没有任何端点导入或使用**。属潜在问题与文档漂移；推送后清理死代码或对齐文档时一并处理。

## 五、扫描边界

- 未发现 webhook 签名校验、HMAC 请求签名等其它密钥比较路径。
- 未发现 `webui/` 或 dashboard JS 做服务端密钥比较（客户端只保存/发送 token）。
- Worker 侧问题不在「比较方式」而在「整段未启用认证」（R3，`worker.py:385`），单独等用户拍板。
