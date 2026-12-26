# `role-hub`

多角色 AI 研发协作网关、声明式角色护栏包与 GitHub 签收控制器（`Python >= 3.10`，仅 `PyYAML` + `jsonschema` 两项极简运行依赖）。

## 核心架构分层

- `src/role_hub/core/`：L1 纯判定核（零 I/O，涵盖状态机、签收守卫、多项目 Topic 路由、2 轮熔断与会话轮转）
- `src/role_hub/adapters/`：L2 薄 I/O 适配层（SQLite WAL 单线程序列化、Telegram Bot API、GitHub `gh` CLI、Git Worktree 三校验、无头 `agy` 沙箱执行、Unix Socket `0600` IPC 与备忘录）
- `src/role_hub/orchestrator/`：L3 单例编排核（`dispatcher`、`regression` 60s 防抖与代次保护、`scheduler` 零 Token 巡检）
- `src/role_hub/cli/`：L4 薄入口壳（`role-hubd`、`role-hub-bridge`、`role-hub-mcp`、`role-hub doctor`）
- `roles/`：静态 6 角色声明式护栏包（`product` / `designer` / `architect` / `dev-hotfix` / `qa` / `security`）

## 快速开始

```bash
pip install -e ".[dev]"
```

1. **本机零入仓配置**：
   - 将 Telegram Bot Token 存入 `~/.role-hub/tg.token`（权限 `0600`）或通过环境变量 `ROLE_HUB_TG_TOKEN` 传入（严禁写入仓库或日志）。
   - 参考 [templates/projects.example.yaml](./templates/projects.example.yaml) 创建 `~/.role-hub/projects.yaml`（权限 `0600`）。
2. **环境体检**：
   ```bash
   role-hub doctor --repo . --state-dir ~/.role-hub --json
   ```
3. **启动网关与桌面端桥接**：
   ```bash
   role-hubd --config ~/.role-hub/projects.yaml --state-dir ~/.role-hub
   role-hub-bridge status --project <project_id>
   ```

## 单群多项目 Topic 路由

支持在 **1 个 Telegram 超级群**内通过 Topics 绑定多个 GitHub 仓库：

- **动态绑定（推荐）**：在目标 Topic 内由项目 `owner` 执行 `/bind <project_id> [feature|hotfix]`（0 Token 写入 SQLite `topic_bindings`）。
- **查看绑定**：`/projects`（0 Token 列出当前群项目与动态绑定关系）。
- **静态映射**：在 `projects.yaml` 中为每个项目可选配置 `default_thread_id` 与 `topic_ids`（同群静态 Topic 冲突启动即报错）。
- **防串台**：未绑定 Topic 收到 `@role` 或项目指令时 Fail-Closed 提示绑定（不调 LLM）；陌生人静默返回 `ERR_AUTH_DENIED`。

## 插件项目发布关单流程

在项目配置中设置 `release_flow: true`，适用于无需独立 UI 设计与 QA 环节的插件仓。产品、开发、架构师入口继续可用；普通工单使用 `type:*` 与 `stage:prep`，保留所有版本库 CI 和自动化测试。外部 Issue 仍只静默通知，不自动执行。

- 工单卡提供暂停、恢复与二次确认取消。暂停保留受管工作树，停止本工单任务；恢复重新派发已停止任务。取消仅清理本工单登记的工作树与分支，异常时保留记录并提供重试入口。未登记的其他宿主工作树需要由该宿主自行管理。
- 受管开发工单完成后，网关核验角色的实际提交与专属干净工作树，推送对应分支并幂等创建带 `Refs #ID` 的 PR。CI 继续作为合并门禁。
- 发布自动关单仅适用于 RoleHub 创建的工单、同仓合入目标分支的 PR（正文单独一行 `Refs #ID`）、真实通过的 CI 和包含对应合并提交的非草稿、非预发布 GitHub Release。关单由网关事务授权，跨仓协调母单在所有子单发布关闭后收口。
- 已发布工单的受管工作树只有在干净且提交有合并依据时才能回收；不得丢弃发布后额外改动。
- 启用 PR 审批规则时，需人工审批或合并的 PR 先使用本机 Delegate 对固定提交范围执行架构审查。受管开发将主开发宿主与交付 PR、提交和目标分支关联，审查时通过 `--author-host` 使用 Delegate 配置的审查后端。报告必须完整且无阻断。目标分支、基础提交或 HEAD 变化会使旧审批失效。T4 人工审批继续遵循 Autopilot 门禁；RoleHub 的门禁覆盖通过其审批入口操作的 PR。
- 架构审查阻断的受管开发 PR 自动交回原工单整改。同仓、已登记的原 PR 与实际提交必须一致，最多两轮；外部或未登记 PR 显示人工整改通知。首轮完整审查，同基线、同范围的后续整改使用原报告定向复审，仅核验旧阻断和新增实质风险；审查范围、基线或提交历史变化及旧报告缺失时重新完整审查。普通建议不阻断。审查结论按固定提交在 PR 下留下简洁评论，具体问题在 TG 查看。非自动合并 PR 尚未满足条件时显示等待原因，满足条件后仍使用原审批门禁。
- 版本文件变化的 PR 在合并授权卡标注发版版本。合并后，当前主干 CI 全绿且版本尚未发布时才生成独立的发布授权卡；Owner 点击后重新核对版本、目标提交与 CI。插件的 `auto-confirm` 继续调用已有 Autopilot 发布驱动，`human` 策略记录授权并提示人工发版。

### 开 PR 前复用终检

已启用架构审查的项目可在本机用以下命令完成一次终检。先确认允许外发这次变更，并核实主开发宿主。命令会实际调用 Delegate，使用 `~/.role-hub/projects.yaml` 和同目录的 `state.db`。

```bash
role-hub pre-review --project <project_id> --base <目标分支完整SHA> --head <待交付完整SHA> --author-host <codex|claude-code|agy>
```

基线须为 HEAD 的祖先。命令返回本地 JSON，退出码 0 表示已登记，1 表示未通过或不可用，2 表示参数错误。不要将本机报告路径贴入 PR。

首次审查同仓 PR 时，网关核对项目、仓库、目标分支（`staging_branch`）、两端提交、完整变更指纹和报告摘要。只复用通过的异厂商 `delivery-v2` 完整首审。报告缺失、内容变化或校验不符时按原流程审查。已阻断的 PR 仍走整改复审。命令不接受报告导入，宿主参数仅供选择和核对审查方。T4 自动动作仍须从受管交付独立确认主开发宿主，并满足原有授权和门禁。

### TG 工单操作与状态变化

开启 `release_flow: true` 后，TG 内的受管工单按以下阶段推进，按钮顶部状态标签随各阶段实时更新：

1. **正常开发与人工控制**：
   - 在工单卡片点击角色入口（如 `▶️ 开始开发` 或交接角色按钮）后，状态同步为 `✅ 已启动 <角色名>`；受管开发任务开始执行后更新为 `开发中`，卡片下方持续提供 `⏸ 暂停` 与 `🗑 取消` 控制按钮。
   - **暂停 / 恢复**：点击 `⏸ 暂停` 后停止本工单的受管任务并保留专属工作树，状态变为 `⏸ 已暂停`（若有任务仍在停止中则显示 `⚠️ 暂停待核验`），按钮切换为 `▶️ 恢复` 与 `🗑 取消`；点击 `▶️ 恢复` 重新派发已停止的任务，状态变为 `▶️ 已恢复`（无活跃任务时可再次显示 `▶️ 开始开发`）。
   - **异常重试**：受管开发任务失败或阻断时，状态同步为 `等待处理` 并追加 `🔄 重试`（可重试错误）与 `ℹ️ 详情` 按钮；点击 `🔄 重试` 后变为 `🔄 已安排重试`（未能确认远端工单仍为 `OPEN` 时显示 `等待核验`）。
   - **取消与清理**：点击 `🗑 取消` 后出现 5 分钟有效的二次确认按钮（`⚠️ 确认取消（5分钟）`，过期后点击确认按钮可刷新为 `🔄 已刷新 · 确认取消`）；确认取消后停止任务、回收受管工作树与远端工单分支并关闭工单，状态同步为 `已取消`（清理未完成时显示 `⚠️ 清理待重试` 并提供 `🔄 重试清理`）。
   - **交付 PR**：开发任务通过后，状态同步为 `✅ 开发完成`（重试成功为 `✅ 重试完成`）；网关核验提交与干净工作树，推送分支并幂等创建带 `Refs #ID` 的 PR，同时发送等待 CI 与合并门禁的通知。
2. **PR 通过 CI**：
   - PR 提交后由仓库 CI 承担合并门禁；非自动合并 PR 在尚未满足合并条件时会提示等待原因，满足对应 `pr_approvals` 规则条件（如 `manual_merge_ready` 要求持续 CI 全绿且可合并满 `180s`，`t4_guard_pending` 为 T4 待审）后进入审批流。
3. **需要时架构审查与 Owner 授权**：
   - 启用 `pr_approvals` 时，需人工审批或合并的 PR 先由本机 Delegate 对固定提交范围执行架构审查；若阻断且属受管开发 PR，自动交回原工单整改（最多 2 轮），目标分支、基础提交或 HEAD 变化会使旧审查与审批失效。
   - 审查无阻断后推送 PR 审批卡：T4 规则由 Owner 点击 `✅ 批准 T4` 实时复查并发表 `/t4-approve <base_ref>:<head_sha12>` 评论；合并规则由 Owner 点击合并按钮（如 `🚀 Squash 合并`）并在 60s 内完成原点击 Owner 二次确认后执行合并。
   - 若 PR 递增了版本文件，合并授权卡会标注发版版本；合入主干后若主干 CI 尚未全绿，先提示 `⏳ vX.Y.Z 发版待办 · 等待主干 CI 通过`，待主干 CI 全绿且版本未发布时推送独立发版授权卡（`📦 发版授权 vX.Y.Z`）。Owner 点击 `✅ 授权发布` 后重新核对版本、目标提交与 CI：插件 `auto-confirm` 自动调用 Autopilot 发版流程（完成后标记 `✅ 发版流程执行完成`，受阻标记 `⚠️ 发版执行受阻 · 等待重试`），`human` 策略记录授权并提示人工发版；检测到正式 Release 后发版卡更新为 `✅ 已发布`。
4. **正式发布自动关单**：
   - PR 合并后对应工单保持 `OPEN`，不得提前关单。
   - 当检测到包含对应合并提交的非草稿、非预发布 GitHub Release，且关联 PR 的 CI 全部通过、无未合入同单 PR 时，RoleHub 回收干净的受管工作树并经事务授权自动关闭 Issue，同时将同工单卡片状态同步为 `✅ 已发布 · 已关闭`（跨仓协调母单在所有关联子单均已发布并关闭后收口）。

### 同工单卡片同步范围

- **同步范围**：同工单状态变化时，网关（`outbox_store.sync_issue_cards`）会向同一工单下所有**已登记消息 ID 的控制卡**（发送成功并记录 `message_id` 的工单控制卡，含建单控制卡与已同步过的控制卡）批量下发 `edit_reply_markup`，统一刷新顶部状态标签与控制按钮，同时保留卡片原有的链接按钮与审查详情按钮。
- **升级前未登记旧卡**：升级前已发出、尚未在 `outbox_events` / `tg_issue_creation_notices` 登记 `message_id` 的旧工单卡片不会在静默状态下回溯扫描；但在该旧卡上**首次触发回调操作**时，网关会将其 `message_id` 写入同步记录并立即刷新按钮，此后便纳入同工单卡片的统一同步范围。
- **排队消息对齐**：`tg_message_delivery` 在投递排队中的工单控制卡前会核对最新关单状态与控制卡修订版本，避免旧按钮覆盖新状态；若投递完成瞬间状态已推进，会自动补发一次 `edit_reply_markup` 对齐。
- **历史消息正文保留原事件**：卡片同步仅更新内联键盘与状态标签，**不修改历史消息正文**；每条历史消息正文始终保留当时的原始事件记录（如建单通知、角色交接提醒、开发异常告警等）。

**操作示例**：

1. 提交关联 PR 时，在 PR 正文中使用独立一行 `Refs #工单号`（勿使用 `Closes` / `Fixes` / `Resolves` 等 GitHub 自动关单关键词）：
   ```text
   Refs #123
   ```
2. PR 合入目标分支后，对应工单仍保持 `OPEN` 状态。
3. 仅当非草稿、非预发布的正式 GitHub Release 包含对应合并提交且 CI 全部通过时，RoleHub 才会自动关闭该工单。

## 多项目组聚合与四级防刷屏推送（P0–P3）

- **共享总览与运维 Topic**：同群多项目可共享 `announce_thread_id`（总览/发版/T4 待拍板）与 `ops_thread_id`（运维告警），每张卡片首行统一带 `【project_id · 类型】`。
- **四级推送漏斗**：
  - **P0（响铃）**：T4 待拍板、健康探活故障（按群去重 + 冷却防刷屏）、熔断/阻断故障；
  - **P1（静默 `disable_notification`）**：发版播报（自动聚合关联 Issue）、新建单（网关已入队的创建卡片持久化去重，其他新单单批 >3 条自动合并）、部署就绪、恢复通知、有待办时的每日巡检；
  - **P2（原地改卡 `editMessageText`）**：`enqueue_issue_status_card` 按哈希幂等更新单张状态卡（原消息删除时自动重建）；
  - **P3（抑制）**：超 600 字/10 行自动截断并附详情链接，空巡检无事不报，首次 Release/Issue 轮询静默 seed 不倒灌历史。
- **可扩展 PR 人工审批与 TG 闭环（`pr_approvals`）**：在 `projects.yaml` 按项目声明启用规则（内置 `t4_guard_pending`、`manual_merge_ready`、`label_required`，支持扩展规则注册表）；`manual_merge_ready` 自动跳过已开启 `autoMergeRequest`、Draft 或带忽略标签（`hold`/`wip`/`do-not-merge`）的 PR，并在 `(pr, head_sha)` 持续绿灯且可合并满 `180s` 后推送审批卡；`label_required` 自动跳过 Draft（按 `skip_draft`）与忽略标签；`t4_guard_pending` 仅按 `skip_draft` 跳过 Draft（绝不因 `autoMergeRequest` 或忽略标签隐藏 T4 安全门禁）；非 T4 规则首次启用默认静默建基线，不刷屏历史 PR，存量直接呈现在置顶看板：
  - `t4_guard_pending`：Owner 点击后异步实时复查并提交完整 `/t4-approve <base_ref>:<head_sha12>` 评论，严禁混配一键合并动作；
  - `manual_merge_ready`：默认支持 **60s 原点击 Owner 二次确认** 的 Squash 合并（`--match-head-commit`，严禁 `--admin`/`--auto`，Fork PR 自动跳过 `--delete-branch`），取消操作原子撤销对应的确认令牌；保守项目可设为 `actions: [notify_only]`；
  - **按规则预授权，默认关闭**。设置 `release_flow: true` 或 `pr_approvals.require_arch_review: true` 只启用架构审查。须分别给 `t4_guard_pending`、`manual_merge_ready` 设置 `execution_mode: auto_on_arch_pass` 才能自动代评、受控即时合并。发版仍由 Owner 单独批准。
  - T4 自动动作要求受管交付的主开发宿主可核验，完整报告的审查后端及厂商匹配且 `same_vendor` 明确为 `false`。主开发未知、同厂商、历史证据不足时保留普通审查结论，转人工处理。普通非 T4 合并以门禁明确返回 `non-t4` 为准。里程碑、MS-Final、治理门禁及指定高可信终检须另核对异厂商验证结果，可复用符合要求的报告。
  - 当前任务要求在 T4 停下时，应在审批轮询前为 PR 加上 `hold`。自动动作必须有真实 CI 通过及不可变变更路径。默认保护路径和两仓授权规则自身始终转人工，`never_auto_approve_paths` 可追加保护。预授权评论提交后仍须等待真实门禁转绿，超出 `auto_t4_timeout_sec` 转人工核查。严格分离模式只接受规定审批人 Review。
  - 执行前复核目标分支、基础提交和 HEAD。合并使用 `--match-head-commit`，GitHub 不支持原子绑定基础提交。若需避免目标分支推进的竞态，请启用 “Require branches to be up to date before merging”。
- **CLI / 插件仓免 Staging**：将 `deploy_workflow` 设为 `""` 或 `null` 即可跳过 Staging 部署轮询。

## 标准化接入与桌面端工单

```bash
# 预览并接入新仓库（默认 dry-run，传 --confirm 备份写回 projects.yaml 并幂等补齐标准 Labels）
role-hub onboard --repo owner/name --local-path <repo_dir> --config ~/.role-hub/projects.yaml --confirm --json
# 批量补齐已接入仓库缺失的标准 GitHub Labels
role-hub onboard --sync-labels --config ~/.role-hub/projects.yaml --confirm --json
# 桌面端工单创建与只读查询（同 MCP: role_hub_ticket_create / role_hub_tickets）
# 必传目标仓或 linked worktree 绝对路径 --repo-path；可省略 --project 由网关自动推导，加 --dry-run 可预览落库目标
role-hub-bridge ticket-create --repo-path <repo_dir> --title "..." --type chore --in-scope "..." --out-of-scope "..." --dry-run --idempotency-key <key>
role-hub-bridge tickets --project <id> --state all --limit 15
```

## 本地验证命令

```bash
ruff check src tests
PYTHONPATH=src python3 -m unittest discover -s tests -t . -v
PYTHONPATH=src coverage run --branch --source=src/role_hub/core -m unittest discover -s tests/unit -t .
coverage report -m --fail-under=95
role-hub doctor --offline --repo . --json
```

## 权威文档索引

- [docs/PRD.md](./docs/PRD.md) · [docs/GLOSSARY.md](./docs/GLOSSARY.md) · [docs/FLOWS-AND-STATES.md](./docs/FLOWS-AND-STATES.md)
- [docs/CONTRACTS.md](./docs/CONTRACTS.md) · [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md) · [docs/ROLE-HARNESS-SPEC.md](./docs/ROLE-HARNESS-SPEC.md)
- [docs/TESTING-STRATEGY.md](./docs/TESTING-STRATEGY.md) · [spec/CAPABILITY-MAP.md](./spec/CAPABILITY-MAP.md) · [CONSTRAINTS.md](./CONSTRAINTS.md)
