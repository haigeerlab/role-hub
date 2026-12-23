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
- 启用 PR 审批规则时，需人工审批或合并的 PR 先使用本机 Delegate 的 AGY 后端对固定提交范围执行架构审查。报告必须完整且无阻断。目标分支、基础提交或 HEAD 变化会使旧审批失效。T4 人工审批继续遵循 Autopilot 门禁；RoleHub 的门禁覆盖通过其审批入口操作的 PR。
- 架构审查阻断的受管开发 PR 自动交回原工单整改。同仓、已登记的原 PR 与实际提交必须一致，最多两轮；外部或未登记 PR 显示人工整改通知。首轮完整审查，同基线、同范围的后续整改使用原报告定向复审，仅核验旧阻断和新增实质风险；审查范围、基线或提交历史变化及旧报告缺失时重新完整审查。普通建议不阻断。审查结论按固定提交在 PR 下留下简洁评论，具体问题在 TG 查看。非自动合并 PR 尚未满足条件时显示等待原因，满足条件后仍使用原审批门禁。
- 版本文件变化的 PR 在合并授权卡标注发版版本。合并后，当前主干 CI 全绿且版本尚未发布时才生成独立的发布授权卡；Owner 点击后重新核对版本、目标提交与 CI。插件的 `auto-confirm` 继续调用已有 Autopilot 发布驱动，`human` 策略记录授权并提示人工发版。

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
  - `manual_merge_ready`：默认支持 **60s 原点击 Owner 二次确认** 的 Squash 合并（`--match-head-commit`，严禁 `--admin`/`--auto`，Fork PR 自动跳过 `--delete-branch`），取消操作原子撤销对应的确认令牌；保守项目可设为 `actions: [notify_only]`。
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
