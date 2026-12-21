# Gate-0 本机实证报告（M0.2 `gate0-probes`）

> 全部本机路径与用户名已脱敏占位（`<HOME>` / `<TMPDIR>`）。

## 1. 实证汇总

| 编号 | 实证项 | 状态 | 核心结论 |
| :--- | :--- | :--- | :--- |
| `G0-1` | `agy` 无头调用、沙箱隔离、订阅计费与超时回收 | **PASS**（已固化参数差异） | 真实 `agy` CLI v1.6.1 拒绝 `--server` + `-p` 组合；独立无头 `agy -p` 复用本机订阅登录态并严格输出 schema 校验后的 JSON，沙箱/空 `GH_CONFIG_DIR`/`sandbox-exec`/`killpg` 均实测通过 |
| `G0-2` | 桌面端后台 `wait` 唤醒与取消语义 | **PASS** | 后台等待命令退出输出统一 JSON 信封后可靠触发 AGY Reactive Wakeup；客户端收到 `SIGTERM` 中止后服务端任务继续完成并保留于收件箱可供 `inbox` 补收 |
| `G0-3` | TG 单 Bot 可见性、Topic 路由与 Actions `deploy_workflow` 字段 | **PASS** | `getMe.can_read_all_group_messages=true`、`getChat.is_forum=true`、Topic 双向收发 `message_thread_id=3` 实证通过；Pilot 私有仓 `deploy-staging.yml` 实跑返回完整 6 字段（`databaseId`/`headSha`/`status`/`conclusion`/`createdAt`/`updatedAt`） |

## 2. `G0-1` 实测细节与固化参数

### 2.1 `--server` 组合差异（关键发现）
- `agy --server -p ...` 返回退出码 `1`：`Error: --server is only supported for interactive local sessions`。
- `agy -p ...`（独立进程，不传 `--server`）返回退出码 `0`，直接复用本机保存的 CLI 订阅凭据，且独立进程隔离反而优于共享服务端进程。
- 探测期间临时拉起的 `agy server` 已执行 `agy server stop` 清理完毕。

### 2.2 固化至 `adapters/agy_runner.py` 的调用命令模板
```text
agy -p "<prompt>"
  --output-format stream-json
  --json-schema <role_result.schema.json>
  --mode <plan|accept-edits>
  --sandbox
  --effort <low|medium|high>
  --print-timeout <timeout_sec>s
  [-r <conversation_id>]
```
- **NDJSON 事件结构**：`event: "init"`（含 `conversation_id`、`permission_mode: "proceed-in-sandbox"`）→ `event: "step_update"` → `event: "result"`（含 `result.status == "SUCCESS"`、`result.conversation_id`、`result.structured_output`、`result.usage`）。
- **Schema 自动纠偏**：实测当模型首轮输出非法 checklist `id`（`"run-cmd"`）时，CLI 自动追加校验轮次将其修正为 `"QA-1"` 后再返回 `structured_output`。
- **0 Token 探活与配额命令**：`agy usage`（返回退出码 `0` 与各模型族剩余周/5 小时配额百分比）。

### 2.3 隔离与超时回收实证
- `GH_CONFIG_DIR=<TMPDIR>/empty_gh_cfg gh auth status` → 退出码 `1`（`You are not logged into any GitHub hosts`）。
- `agy -p --sandbox` 内执行 `gh auth status` → `operation not permitted`（`~/.config/gh/config.yml`）；读取工作区外哨兵文件 → `Operation not permitted`。
- `/usr/bin/sandbox-exec -f deny_rolehub.sb /bin/cat <TMPDIR>/fake_role_hub/sentinel.txt` → 退出码 `1`（`Operation not permitted`）。
- `start_new_session=True` + `os.killpg(pgid, SIGTERM)` → 子进程组干净退出（`returncode=-15`），无孤儿残留。

## 3. `G0-2` 实测细节
- 后台 `wait` 探测任务在 `2s` 后输出标准 JSON 信封并退出（`exit 0`），AGY 宿主自动唤醒本会话并投递完整 stdout。
- 模拟客户端中止探测：客户端收 `SIGTERM` 退出（`client_rc=-15`），服务端任务继续执行完成（`server_completed=true`）并将 `PASS` / `is_read=0` 写入收件箱文件可供 `inbox` 补收。

## 4. `G0-3` 实测细节（阶段 B 真机补全）
- **TG SSL 适配修复**：实测 macOS Python.org 3.10.7 framework 默认缺失 CA bundle 导致 `urllib` 请求 TG API 报 `CERTIFICATE_VERIFY_FAILED`；已在 `adapters/telegram.py` 增加严格 TLS 校验下的系统 `/etc/ssl/cert.pem` 回退。
- **TG 可见性与 Topics**：
  - 首次探测捕获 Bot Privacy Mode 尚未生效（`can_read_all_group_messages=false`），人工在 `@BotFather` 关闭 `Group Privacy` 后复测通过：`can_read_all_group_messages=true`、`is_bot=true`。
  - `getChat` 返回 `type="supergroup"`、`is_forum=true`。
  - 出站创建并发送 Topic 消息实测返回 `message_thread_id=3`、`message_id=4`。
  - 入站 `getUpdates` 实收人类在 Topic 内发送的消息：`message_id=5`、`from_is_bot=false`、`message_thread_id=3`（文本含 `@designer`）。
- **GitHub Actions `deploy-staging.yml` 真实输出字段**：
  - 私有 Pilot 仓 `haigeerlab/role-hub-pilot` `main` 推送自动触发 Run `databaseId=50776607698`：`status="completed"`、`conclusion="success"`、`headSha="8a07644ea0e45542c9e75355cd6b4394dc4a6fe8"`、`createdAt="2026-12-21T10:06:00Z"`、`updatedAt="2026-12-21T10:06:14Z"`。
  - `adapters/github.py:list_deploy_runs` 的 6 字段契约与真实返回完全一致，无需调整。

