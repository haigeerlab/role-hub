# `role-hub` 外部系统与跨组件硬契约规范（CONTRACTS v1.2 最终定稿）

> **状态**：Phase 2 最终定稿（已完成 Codex + Claude Opus 5.5 两轮红队审查闭环；所有角色 ID、标签名、指令与错误码严格对齐 [GLOSSARY.md](./GLOSSARY.md)）
>
> **交叉索引**：[PRD.md](./PRD.md) · [GLOSSARY.md](./GLOSSARY.md) · [FLOWS-AND-STATES.md](./FLOWS-AND-STATES.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [ROLE-HARNESS-SPEC.md](./ROLE-HARNESS-SPEC.md) · [TESTING-STRATEGY.md](./TESTING-STRATEGY.md)

---

## 全局契约纪律

1. **版本演进（V1 同步升级）**：所有 JSON 契约均携带 `schemaVersion: 1`；V1 阶段网关与 `role_result.schema.json` 同仓同步升级，不引入跨版本协商复杂度；后续仅允许向后兼容新增可选字段。
2. **统一响应信封**：所有 CLI / 本地桥接接口统一返回以下结构（严禁混用裸字符串、抛异常或空返回值）：
   ```json
   {
     "schemaVersion": 1,
     "ok": true,
     "data": {},
     "error": null
   }
   ```
   失败时 `ok: false`、`data: null`，`error` 结构固定为：
   ```json
   {
     "code": "ERR_CONTRACT_INVALID",
     "message": "人类可读错误说明",
     "retryable": false,
     "details": {}
   }
   ```
3. **意图派生幂等键 + SQLite `UNIQUE` 原子占坑与崩溃恢复**：
   - 禁止用随机 UUID 或时间戳作为幂等键；
   - TG 入站：`tg:<chat_id>:<message_id>`；
   - 测试环境部署（**批次级**）：`deploy:<repo>:<deploy_sha>`（`request_hash` **仅覆盖 `(repo, deploy_sha)`**；Actions 与手动 `/deployed #ID <sha>` 共享同一批次，手动 `#ID` 在 `DIFF` 阶段以合并/追加语义写入 `deploy_batches`，不进入哈希）；
   - 桌面端桥接：`bridge:<project>:<issue>:<client_intent_id>`；
   - **状态机与崩溃恢复**：`IN_PROGRESS`（记录 `task_id` 与 `started_at`）→ `SUCCEEDED | FAILED_RETRYABLE | FAILED_TERMINAL`；守护进程重启后核验未完成任务 `(pgid, proc_start_time, cmd_fingerprint)`（全一致才回收孤儿进程，防 PID 复用误杀），统一复位为 `FAILED_RETRYABLE` 重入，绝不把未完成占坑当已完成永久跳过；
   - **同键异载荷保护**：若 `UNIQUE` 冲突且 `request_hash` 与既有记录不一致，直接返回 `ERR_CONTRACT_INVALID`（禁止静默回放旧结果）。
4. **不可信外部边界（Fail-Closed 校验）**：以下 3 类输入进入网关逻辑前必须做 Schema 与类型校验，失败直接拒绝：
   - Telegram Bot API `Update` 载荷；
   - GitHub Issue 正文定界块、评论签收标记行与 PR 正文；
   - `agy --server -p --output-format stream-json` 子进程输出。

---

## 一、契约 1：GitHub Issue 模板、产物索引区与签收协议

### 1.1 标准 Issue 模板字段

| 模板文件 | 必含字段 | 默认自动标签 |
| :--- | :--- | :--- |
| `.github/ISSUE_TEMPLATE/feature.yml` | 需求目标、明确不做、影响范围（是否涉 UI / 架构）、验收标准（Given-When-Then）、产物索引区定界块 | `type:feature`、`needs:qa`、`stage:prep` |
| `.github/ISSUE_TEMPLATE/bug.yml` | 复现步骤、实际 vs 预期、日志/截图、发生环境、严重级别、4 段因果链占位、产物索引区定界块 | `type:bug`、`needs:qa`、`stage:prep` |
| `type:chore`（复用 `feature.yml`） | V1 不另建独立模板；非必填章节显式填 `N/A` | `type:chore`、`needs:qa`、`stage:prep` |
| `type:followup`（网关自动创建） | 由 `/override-close` 生成，自动继承原单产物索引区、原单链接与被跳过的走查标签 | `type:followup`、`needs:qa`、`stage:in-staging` |

### 1.2 产物索引区（机器可解析定界块）

固定置于 GitHub Issue 正文顶部，网关与所有角色只解析定界块内键值，严禁从长篇聊天中猜路径：

```markdown
<!-- role-hub:artifact-index:begin -->
```yaml
schemaVersion: 1
prd: "docs/reqs/128/01-prd.md"
prototype: "N/A"
design_canvas: "https://stitch.example/project/128"
design_doc: "docs/reqs/128/03-design.md"
tokens: "packages/tokens/src/tokens.json"
adr: "N/A"
openapi: "N/A"
test_plan: "docs/reqs/128/04-test-plan.md"
test_routes: ["/billing/export"]
test_ids: ["export-modal-open", "export-submit-btn"]
prs: [135]
```
<!-- role-hub:artifact-index:end -->
```

| 字段 | 类型 | 必填说明 | 写入角色 |
| :--- | :--- | :--- | :--- |
| `schemaVersion` | `int` | 固定为 `1` | 建单 / 网关 |
| `prd` | `string` | PRD 路径（Bug 单填 `N/A`） | `product` |
| `prototype` | `string` | 低保真原型路径或链接（无则 `N/A`） | `product` |
| `design_canvas` | `string` | Stitch/画布链接（无 `ui-change` 填 `N/A`） | `designer` |
| `design_doc` | `string` | 视觉标注与组件映射文档路径（无则 `N/A`） | `designer` |
| `tokens` | `string` | Design Token 文件路径（无则 `N/A`） | `designer` |
| `adr` | `string` | 架构决策文档路径（无 `needs:arch` 填 `N/A`） | `architect` |
| `openapi` | `string` | 接口契约路径（无则 `N/A`） | `architect` |
| `test_plan` | `string` | 验收测试矩阵与用例路径 | `qa` |
| `test_routes` | `string[]` | 本次改动涉及的前端路由列表 | `developer` / `qa` |
| `test_ids` | `string[]` | 约定的关键 `data-testid` 列表 | `qa` / `developer` |
| `prs` | `int[]` | 关联 PR 编号列表（支持多 PR 汇总） | 网关 / `developer` |

### 1.3 走查 Checklist 与防篡改签收标记行

- **打回 Checklist 行正则**：
  ```regex
  ^- \[( |x)\] \[(UI|QA|ARCH|PM)-([1-9][0-9]*)\] .+ — .+$
  ```
- **角色签收机器标记行（人类可读镜像）**：
  ```markdown
  <!-- role-hub:signoff role=designer sha=0123456789abcdef0123456789abcdef01234567 status=PASS -->
  ```
  **防伪真相源**：该评论标记行仅作可读镜像；**网关关单门禁唯一信任本地 SQLite `signoffs` 表中由授权角色任务写入的可信记录（绑定 `task_id`、`role_id`、`issue_id`、`deploy_sha`）**，外部手工伪造评论无法通过签收校验。
- **PR 关联与自动关单全入口兜底**：
  - 允许：`Refs #<id>`（或 `Ref #<id>`）；
  - **禁止正则**（统一覆盖 `dev-feature` 与 `dev-hotfix` 全泳道）：`(?i)\b(closes|closed|close|fixes|fixed|fix|resolves|resolved|resolve)\s+#[0-9]+\b`；
  - GitHub 轮询兜底监听未授权 Issue 关闭事件：**必须命中 SQLite `issue_closures` 网关关单授权记录**（正常 `qa` 通过 2.1 关单 / `/cancel` / `/override-close` / 网关执行的 `invalid`·`duplicate`），否则一律自动重开并恢复 `stage:in-staging` 与告警（**绝不以 GitHub 标签或 `signoff:qa` 存在作为豁免依据**）。

---

## 二、契约 2：项目绑定配置与 Telegram 收发协议

### 2.1 `projects.yaml` 配置 Schema

> **密钥红线**：TG Bot Token 与 GitHub 凭据严禁写入 `projects.yaml`，仅填写环境变量名或由系统钥匙串读取。

```yaml
schemaVersion: 1
projects:
  - project_id: "pilot-app"
    tg_chat_id: -1001234567890
    repo: "haigeerlab/pilot-app"
    local_path: "~/Documents/haigeerlab/pilot-app"
    worktree_root: "~/Documents/haigeerlab/.worktrees/pilot-app"
    staging_branch: "main"
    staging_url: "https://staging.example.invalid"
    deploy_workflow: "deploy-staging.yml"
    ui_globs: ["apps/*/src/**/*.tsx", "**/*.css", "**/tokens.json", "DESIGN.md"]
    arch_globs: ["package.json", "pnpm-lock.yaml", "**/openapi.yaml", "CONSTRAINTS.md"]
    owner_tg_ids: [100000001]
    collaborator_tg_ids: [100000002]
    topic_bindings:
      default_lane: "dev-hotfix"
```

### 2.2 入站消息过滤与 Topic 路由规则

1. **V1 Pilot 默认单主 Bot + 角色显示名前缀**（如 `【设计师】`，配置预留可选分角色发声 Token 映射；Bot 自发消息一律忽略）。
2. **权限校验**：按 `from.id` 查 `owner_tg_ids` → `owner`；查 `collaborator_tg_ids` → `collaborator`；均未命中 → `ignored`（记 `ERR_AUTH_DENIED` 静默丢弃）。
3. **无 `@` 即挂机**：消息既不含 `@<role>` Mention 也不以受控 `/` 指令开头时，直接丢弃（0 Token）。
4. **幂等占坑与游标推进**：严格遵循全局契约纪律第 3 条（`tg:<chat_id>:<message_id>` 同键同载荷去重/回放、同键异载荷报 `ERR_CONTRACT_INVALID`）；**先将任务可靠持久化入队，再推进 Bot 级 `tg_last_update_id`**（离线补收受限于 Telegram 平台保留窗口，消息可见性与 Topic 路由在 Day-0 `G0-3` 中实证）。
5. **双泳道路由**：`topic_bindings` 中已显式绑定为某需求 `#ID` 的 Topic 内 `@developer` → `dev-feature`；其余新 Bug Topic 或显式 `@热修开发` → `dev-hotfix`。
6. **单群多项目（Topic 绑定，按需启用）**：同一 `tg_chat_id` 可配置多个项目（通过可选字段 `default_thread_id` 与 `topic_ids` 做静态映射，同群静态 Topic ID 冲突启动即 Fail-Closed 报错）。运行态支持 0 Token 指令：
   - `/projects`：列出当前群已注册项目与动态 Topic 绑定关系；
   - `/bind <project_id> [feature|hotfix]`（仅目标项目 `owner` 可执行）：将当前 Topic 动态绑定至指定项目及默认开发泳道（写入 SQLite `topic_bindings` 表）。
   - 多项目群消息解析优先级：显式 `[<project_id>]` 标签或 `/bind|/status <project_id>` → 动态 `topic_bindings` → 静态 `topic_ids`/`default_thread_id` → 未绑定且含 `@`/指令时 **Fail-Closed 提示绑定**（不猜测、不调 LLM；普通闲聊静默丢弃；陌生人静默返回 `ERR_AUTH_DENIED` 不泄漏项目列表）。
   - 多项目群出站告警/播报默认落入对应项目的 `default_thread_id` 并附 `[<project_id>]` 前缀。

### 2.3 出站消息极简模板（防群刷屏）

- **角色常规交付模板（严格 4 行以内）**：
  ```text
  【{role_display}】#{issue_id} {action_result}
  产物：{artifact_path_or_pr_link}
  摘要：{one_to_two_line_summary}
  下一步：{next_action_or_mention}
  ```
- **零 Token 部署播报卡模板**：
  ```text
  🚀 测试环境已就绪（{short_sha}）
  本次合入：PR #{prs} → 关联工单：#{issues}
  命中标签：{labels}
  建议走查：{suggested_mentions}（回复后开工，未 @ 不消耗 Token）
  ```
- **零 Token 每日沉底巡检卡模板**：
  ```text
  📋 每日工单巡检（0 Token）
  待设计走查：{design_pending_issues}
  待测试回归：{qa_pending_issues}
  待修复打回：{changes_requested_issues}
  待你拍板 / 熔断：{owner_pending_issues}
  ```

---

## 三、契约 3：AGY 桌面端桥接接口（`role-hub-bridge`）

本机传输与业务授权边界：**V1 仅实现 Unix Domain Socket（默认 `~/.role-hub/bridge.sock`，文件权限 `0600` + `LOCAL_PEERCRED`/`SO_PEERCRED` 同 UID 校验 + 仅发给桌面端 MCP 壳的 per-client 随机令牌）**，移除 TCP 备选分支。该令牌绝不注入角色子进程环境（且子进程在 `G0-1` 中实证沙箱拒访 `~/.role-hub/`），从而阻止同 UID 角色子进程直连 socket 冒充 `owner`；同时**所有桥接请求必须经过与 TG 入站完全一致的项目、角色、动作与状态门禁**。所有子命令均返回全局统一 JSON 信封。

### 3.1 子命令契约表

| 子命令 | 核心输入参数 | 退出码 | 用途 |
| :--- | :--- | :--- | :--- |
| `role-hub-bridge send` | `--project <id>` `--issue <int>` `--to <role_id>` `--mode sync_wait\|async_fire` `--message <str>` `[--artifacts <path,...>]` `--idempotency-key <key>` | `0` 成功 / `1` 业务拒绝 / `2` 契约非法 | 从 AGY 桌面端发消息给群内指定角色，同步镜像到对应 TG Topic |
| `role-hub-bridge wait` | `--task-id <str>` `[--timeout <sec=180>]` | `0` 收到回复 / `124` 超时(`ERR_TIMEOUT`) / `2` 非法参数 | 供 `sync_wait` 模式在桌面端后台非阻塞等待，收到回复立刻退出唤醒桌面端 |
| `role-hub-bridge inbox` | `--project <id>` `[--issue <int>]` `[--unread-only]` | `0` 成功 / `2` 非法参数 | 拉取角色异步回信、告警或待认领通知 |
| `role-hub-bridge status` | `[--project <id>]` | `0` 在线 / `1` 离线(`ERR_AGY_OFFLINE`) | 零 Token 查询网关、`agy server`、队列与最近 `last_green_sha` |
| `role-hub-bridge ticket-create` | `--repo-path <abs_dir>` `[--project <id>]` `--title <str>` `[--type feature\|bug\|chore]` `[--summary <str>]` `[--in-scope ...]` `[--out-of-scope ...]` `[--acceptance ...]` `[--related-ref ...]` `[--label ...]` `[--dry-run]` `--idempotency-key <key>` | `0` 成功 / `2` 契约非法或归属冲突 | 基于目标仓库（含 linked worktree）强校验归属后幂等建 GitHub Issue 并通知 TG（同 MCP `role_hub_ticket_create`） |
| `role-hub-bridge tickets` | `[--project <id>]` `[--state open\|closed\|all]` `[--limit 1..50]` `[--query <str>]` | `0` 成功 / `2` 非法参数 | 零 Token 只读查询一个或全部已接入项目的近期 GitHub Issue（同 MCP `role_hub_tickets`） |

> **`ticket-create` 归属校验硬规则（Fail-Closed）**：
> - `repo_path` / `--repo-path` 为必填的本地绝对路径（拒绝符号链接逃逸、非目录、非 Git 目录与无 `origin` 目录）；网关经 `git rev-parse --path-format=absolute --git-common-dir` 还原主仓根路径并与 `git remote get-url origin` 规范化 slug 共同比对 `projects.yaml`。
> - `project` 为可选参数：省略时由网关根据 `repo_path` 自动推导唯一合法项目；显式传入时必须与推导结果严格一致，否则直接返回 `ERR_CONTRACT_INVALID` 拒绝。
> - **单仓与跨仓纪律**：单仓需求必须传目标仓 `repo_path`；跨仓需求按受影响仓库各自建单（通过 GitHub Project 看板汇聚），严禁借壳建到 `role-hub`。
> - **版本闸门**：CLI/MCP 建单前查询网关的 `ticketCreateContractVersion`；守护进程未支持当前契约时直接拒绝，升级守护进程后再试。
> - **预览闸门**：传入 `dry_run: true` / `--dry-run` 时完整执行校验与归属解析，返回 `{dryRun: true, project, repo, title, labels, projectBoardName, tgThreadId}`，不写 GitHub Issue、不发 TG、不占用幂等键。

### 3.2 `send` 成功响应示例

```json
{
  "schemaVersion": 1,
  "ok": true,
  "data": {
    "taskId": "tsk_0195f2a8",
    "mode": "sync_wait",
    "status": "QUEUED",
    "tgMessageId": 4821,
    "sessionState": "FRESH"
  },
  "error": null
}
```

### 3.3 `wait` 成功响应示例

```json
{
  "schemaVersion": 1,
  "ok": true,
  "data": {
    "taskId": "tsk_0195f2a8",
    "fromRole": "designer",
    "status": "PASS",
    "summary": "弹窗间距与圆角已对齐 tokens.json，画布已更新。",
    "artifacts": ["docs/reqs/128/03-design.md", "packages/tokens/src/tokens.json"],
    "signoffTag": null
  },
  "error": null
}
```

---

## 四、契约 4：`agy --server` 调用矩阵与角色护栏包 Schema

### 4.1 `agy` 调用参数矩阵

统一前置：复用本机 `agy server` 登录态（`agy --server -p "<prompt>" --output-format stream-json --json-schema <role_result.schema.json>`），**严禁改走按 API Key 计费的独立 SDK**。*（注：具体参数组合、订阅计费与退出行为须先在 Day-0 `G0-1` 最小实证中核验固化。）*

| 角色 / 泳道 | `--mode` | `--sandbox` | 推荐模型层级 | `--effort` | `--print-timeout` | 会话策略（`-r`） |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `product`（快问答/摘要） | `plan` | `true` | 低耗快模型 | `low` / `medium` | `120s` | 短命（`>=12` 轮落盘重启） |
| `designer`（出稿/走查） | `accept-edits` | `true` | 旗舰多模态 | `medium` / `high` | `300s` | 短命（`>=12` 轮落盘重启） |
| `architect`（契约/审码） | `plan` | `true` | 旗舰强推理 | `high` | `300s` | 短命（`>=12` 轮落盘重启） |
| `dev-hotfix`（热修） | `accept-edits` | `true` | 均衡/强编码 | `medium` / `high` | `600s` | 严格单 Bug 单干净冷启 |
| `qa`（**协作者只读复现**） | `plan`（严格只读） | `true` | 低耗/均衡 | `medium` | `180s` | 单次冷启干净会话 |
| `qa`（测试环境回归） | `accept-edits` | `true` | 均衡长上下文 | `medium` | `600s` | 每次回归冷启干净会话 |

> **说明**：`dev-feature` 直接运行在 Owner 的 AGY 桌面端交互会话内，不由网关无头拉起。

### 4.2 `role_result.schema.json`（角色单次执行结构化输出）

```json
{
  "type": "object",
  "required": ["schemaVersion", "role", "status", "summary", "artifacts", "checklistItems", "signoffAction", "needsOwner"],
  "properties": {
    "schemaVersion": { "type": "integer", "const": 1 },
    "role": { "type": "string", "enum": ["product", "designer", "architect", "dev-hotfix", "qa"] },
    "status": { "type": "string", "enum": ["PASS", "FAIL", "BLOCKED", "STALE", "SKIPPED"] },
    "summary": { "type": "string", "maxLength": 400 },
    "artifacts": { "type": "array", "items": { "type": "string" } },
    "checklistItems": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "checked", "text"],
        "properties": {
          "id": { "type": "string", "pattern": "^(UI|QA|ARCH|PM)-[1-9][0-9]*$" },
          "checked": { "type": "boolean" },
          "text": { "type": "string" }
        }
      }
    },
    "signoffAction": { "type": "string", "enum": ["NONE", "GRANT", "REVOKE", "REQUEST_CLOSE"] },
    "headSha": { "type": ["string", "null"], "pattern": "^[0-9a-f]{40}$" },
    "needsOwner": { "type": "boolean" },
    "ownerReason": { "type": ["string", "null"] }
  },
  "additionalProperties": false
}
```

### 4.3 `roles/<role_id>/contract.yaml` 与 `tools.yaml` 最小示例

```yaml
# roles/designer/contract.yaml
schemaVersion: 1
role_id: "designer"
display_name: "设计师"
required_labels_any: ["ui-change"]
inputs:
  - "artifact-index.prd"
  - "artifact-index.prototype"
  - "DESIGN.md"
outputs:
  - "artifact-index.design_canvas"
  - "artifact-index.design_doc"
  - "artifact-index.tokens"
allowed_write_labels: ["signoff:design", "stage:changes-requested"]
forbidden_actions: ["close_issue", "edit_business_code", "merge_pr"]
checklist_prefix: "UI"
pre_submit_check: "roles/designer/check.py"
```

```yaml
# roles/designer/tools.yaml
schemaVersion: 1
role_id: "designer"
agy_mode: "accept-edits"
sandbox: true
model_tier: "flagship_multimodal"
effort: "medium"
timeout_sec: 600
max_turns_before_restart: 12
allowed_mcp: ["stitch_StitchMCP", "playwright"]
allowed_cli: ["gh", "git"]
```

> **运行时权限说明**：`tools.yaml` 仅声明能力范围；真正的安全边界由子进程环境剥离网关专属凭据（如 TG Bot Token / SQLite 写权）+ `roles/<role_id>/check.py` + 网关代执行层强制落实。
