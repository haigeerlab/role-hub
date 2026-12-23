# 多角色 AI 研发协作系统（`role-hub`）全局术语与字典（GLOSSARY v1.2 最终定稿）

> **地位**：本项目唯一字段名、角色 ID、GitHub 标签、TG 指令、状态枚举与错误码字典（已完成 Codex + Claude Opus 5.5 两轮红队审查闭环）。后续 Phase 4–6 所有文档、提示词、配置与代码必须严格引用本表，严禁自造同义词。
>
> **交叉索引**：[PRD.md](./PRD.md) · [FLOWS-AND-STATES.md](./FLOWS-AND-STATES.md) · [CONTRACTS.md](./CONTRACTS.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [ROLE-HARNESS-SPEC.md](./ROLE-HARNESS-SPEC.md) · [TESTING-STRATEGY.md](./TESTING-STRATEGY.md)

---

## 一、核心架构术语表

| 术语 | 英文 / 简称 | 唯一定义 |
| :--- | :--- | :--- |
| 最终拍板人 | `Owner` | 唯一拥有全权限的人类研发负责人（Tech Lead），负责拍板方案、裁决熔断、T4 审批、特批关单与生产发版 |
| 角色模板 | Role Template | 存放于 `roles/<role_id>/` 的项目无关声明式配置包，定义某职业的通用 SOP、契约、工具与门禁脚本 |
| 角色护栏包 | Role Harness | 绑定在非开发角色上的轻量约束套件（`persona.md` + `contract.yaml` + `tools.yaml` + 可选校验脚本），防止模型自由发挥失控 |
| 项目绑定 | Project Binding | 将 1 个 TG 超级群、1 个主 GitHub 仓库、本地工作区路径与项目专属记忆/设计规范绑定起来的独立实例配置 |
| 短命会话 | Ephemeral Session | 绑定到单个 `Issue #ID + 角色` 的临时 `agy` 会话；任务结束/关单即销毁，绝不跨需求长期复用 |
| 落盘重启 | Flush & Fresh Restart | 防腐化核心机制：单会话达轮次/上下文阈值时，先将最新决议写入 Git 产物或 `todo.md`，再销毁旧会话冷启 0 历史新会话续跑 |
| 双泳道 | Dual-Lane | `developer` 内部物理隔离的两条执行通道：`dev-feature`（桌面端主开发）与 `dev-hotfix`（后台干净 Worktree 临时热修） |
| 产物索引区 | Artifact Index | 固定位于 GitHub Issue 正文顶部的结构化区域，集中登记 PRD、设计稿/Token、架构契约与验收用例路径，是各角色交接唯一入口 |
| 上次全绿指针 | `last_green_sha` | 测试环境最近一次完整回归全绿对应的 Commit SHA；**仅当某 `deploy_sha` 批次关联的全部必需工单均已 PASS 后才原子推进**，用于精确计算下次回归必须覆盖的 PR 集合 |
| 不可变部署版本 | `deploy_sha` | 测试环境实际部署完成并冻结的 40 位 Commit SHA，是批次回归、签收记录与 `last_green_sha` 推进的唯一版本依据（禁止使用浮动 `HEAD`） |
| Telegram 游标 | `tg_last_update_id` | **Bot 级**长轮询偏移量（非项目级），先持久化消息入队再推进游标，补收范围受限于 Telegram 平台保留窗口 |
| 假阳性自查 | False-Positive Self-Check | `qa` 报绿与提单前的强制双重核验：① **3 步 Flaky Triage**（失败先重跑 1 次排抖动 → 对照最新 PRD/设计排旧用例过期 → 确认真 Bug 才提 `[QA-N]`）；② **反作弊核验**（确认用例真实执行非跳过、断言未弱化、真实测试环境 Console/Network 零报错） |
| 2 轮熔断 | 2-Round Circuit Breaker | 同一问题在任意两角色间互审/打回连续 2 轮仍有阻断时强制冻结，交由 `Owner` 裁决 |
| 签收失效 | Signoff Invalidation | 已签收（如 `signoff:design`）记录当时的 Commit SHA；后续若改到对应域文件（如前端 UI/样式），自动撤销签收并提示复核 |

---

## 二、标准角色 ID 与内部泳道字典

| ID | 类型 | 中文显示名 | 说明 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| `owner` | 人类权限角色 | Tech Lead / Owner | 唯一全权限人类账号 | V1 启用 |
| `product` | 顶层角色 | 产品 | 桌面端共创 PRD + 低保真原型 + 验收标准 | V1 启用 |
| `designer` | 顶层角色 | 设计师 | 设计系统/参考定调 + Stitch 抽象 Token 出稿 + Playwright UI 走查 | V1 启用 |
| `architect` | 顶层角色 | 架构师 | 只读方案把关 + ADR/OpenAPI + `arch-harness`/`delegate` 审码 | V1 启用 |
| `developer` | 顶层角色 | 开发 | 对外统一角色名，内部按 Topic 路由至双泳道 | V1 启用 |
| `dev-feature` | 内部泳道 | 主开发（桌面端） | AGY 桌面端 + 特性 Worktree，专攻大功能 | V1 启用 |
| `dev-hotfix` | 内部泳道 | 热修开发（后台，`@热修开发`，兼容 `@热修值班`） | 后台按需冷启短命 Worker + 干净 `main` Worktree | V1 启用 |
| `qa` | 顶层角色 | 测试 | 提前写验收矩阵 + 合后测试环境回归 + **唯一终审关单人** | V1 启用 |
| `devops` | 预留角色槽位 | 运维 | CI/部署/监控与基础设施维护 | V2 预留 |
| `security` | 顶层角色 | 安全审计 | 只读专项安全评审与合规检查（`needs:security` 触发） | V1 启用 |

---

## 三、GitHub Labels 唯一字典

> **硬规则**：`developer` 严禁在 PR 中使用 `Closes #<id>` / `Fixes #<id>` 自动关单，一律使用 `Refs #<id>`；所有角色签收与阶段流转严格按本表标签名匹配。

### 3.1 工单类型标签（互斥，建单必选 1 项）

| 标签名 | 含义 | 允许添加者 |
| :--- | :--- | :--- |
| `type:feature` | 新功能需求单 | `owner` / `product` |
| `type:bug` | 缺陷 / 线上或测试环境 Bug 单 | 任意授权建单方（`owner` / `collaborator` 经网关 / `qa`） |
| `type:chore` | 工程治理、依赖或重构单 | `owner` / `architect` |
| `type:followup` | 由 `/override-close` 生成的事后补走查遗留单 | 网关自动 |

### 3.2 路由需求标签（决定哪些角色必须介入）

| 标签名 | 触发条件与路由效果 | 允许添加者 |
| :--- | :--- | :--- |
| `needs:qa` | **所有工单必带**；决定最终必须经 `qa` 回归并关单 | 建单默认自动打 |
| `ui-change` | 涉及前端页面、交互、视觉或 Design Token 改动；触发 `designer` 出稿与部署后 UI 走查 | `owner` / `product` / `designer` |
| `needs:arch` | 涉及 API/数据模型变更、跨端共用组件、重依赖、鉴权/状态机/核心性能链路；触发 `architect` 出契约与审 PR | `owner` / `product` / `architect` / 网关 Diff 预检 |
| `needs:security` | 涉及鉴权、隔离、权限、用户输入、路径/命令执行、密钥或工作流安全边界；触发 `security` 只读安全审计 | `owner` / `product` / `architect` |
| `priority:p0` | 线上紧急故障；允许 `dev-hotfix` 在同文件冲突时按高优合入并提醒 `dev-feature` `rebase` | 仅 `owner` |

### 3.3 流程阶段标签

| 标签名 | 含义 | 写入者 |
| :--- | :--- | :--- |
| `stage:prep` | 需求/原型/设计/架构/用例准备中 | 网关 / `product` |
| `stage:in-dev` | 已进入 `dev-feature` 或 `dev-hotfix` 编码 | 网关 |
| `stage:in-staging` | PR 已合入测试分支并部署测试环境完成，待回归/走查 | 网关（部署成功后自动） |
| `stage:changes-requested` | 存在未勾选的 `[UI-N]`、`[QA-N]` 或 `[SEC-N]` 问题清单，待开发修复 | `designer` / `qa` / `security` |

### 3.4 角色签收标签（前置齐备后 `qa` 方可关单）

| 标签名 | 含义 | 唯一写入者 | 失效条件 |
| :--- | :--- | :--- | :--- |
| `signoff:arch` | 架构契约与 PR 代码审查通过 | `architect` | 后续新推提交改动架构/契约/依赖边界时自动撤销 |
| `signoff:security` | 专项安全审计与红线检查全部 `[SEC-N]` 通过 | `security` | 后续新推提交改动 `security_globs` 命中文件时自动撤销 |
| `signoff:design` | 测试环境 UI 视觉走查全部 `[UI-N]` 通过 | `designer` | 后续新推提交改动前端 UI/样式/Token 文件时自动撤销 |
| `signoff:qa` | 测试环境回归全部通过（且 3 步假阳性自查通过） | `qa` | 回归未通过或有新代码合入当前工单时不可复用 |

### 3.5 关单与生产发版标签

| 标签名 | 含义 | 唯一写入者 |
| :--- | :--- | :--- |
| `status:ready-for-prod` | 测试环境已通过并正式关单，等待随版本发生产 | `qa`（关单时自动） |
| `released:<tag>` | 已随生产版本 `<tag>`（如 `v1.4.0`）正式上线，替代 `status:ready-for-prod` | 发版脚本 / `owner` |
| `invalid` | 经核实无效/非 Bug 关单 | `qa` / `owner` |
| `duplicate` | 重复工单关单（需在评论指向主单 `#ID`） | `qa` / `owner` |
| `cancelled` | 需求中途取消强行关单（同步回收 Worktree/分支） | 仅 `owner` |
| `override:closed` | 紧急 P0 特批关单（必须同步生成 `type:followup` 遗留单） | 仅 `owner`（`/override-close`） |

---

## 四、Telegram 权限角色与控制指令字典

### 4.1 TG User ID 三级白名单

| 权限级别 | 允许动作 | 禁止动作 |
| :--- | :--- | :--- |
| `owner` | 全部对话、触发所有角色改码、审批 T4、裁决熔断、执行全部控制指令 | — |
| `collaborator` | 群内文字留言（注：“提需求”仅为留言讨论，不触发角色或建单）、查询 `/status`、报 Bug 触发 `qa --mode plan` 只读复现并经网关建 Bug Issue、查看进度 | 严禁直接触发改代码、合 PR、关单、`/cancel`、`/override-close`、`/fallback` |
| `ignored` | 无（静默丢弃并记录 `ERR_AUTH_DENIED` 审计日志） | 全部 |

### 4.2 控制指令表

| 指令 | 最低权限 | 消耗 Token | 作用说明 |
| :--- | :--- | :--- | :--- |
| `/status` | `collaborator` | `0` | 返回本机网关状态、`agy server` 在线态、活跃队列、AGY 配额与最近 `last_green_sha` |
| `/approve [#ID]` | `owner` | `0` | 确认当前卡点（如批准外部协作者提报的 Bug 进入热修、批准熔断裁决） |
| `/deployed [#ID] <sha>` | `owner` | `0` | 声明测试环境已部署不可变 `deploy_sha`（省略 `<sha>` 时只允许取最近一次成功部署 Workflow Run 的 `head_sha`，禁读浮动分支 tip），触发部署批次与播报卡 |
| `/retry` | `owner` | 视任务 | 在限流或临时网络故障后重试队列中被暂停的任务 |
| `/fallback` | `owner` | 视任务 | 在 `ERR_QUOTA_EXCEEDED` 时授权当前队列临时降级至低耗模型继续 |
| `/cancel #ID` | `owner` | `0` | 终止进行中的任务，打 `cancelled` 关闭 Issue 并回收对应 Worktree/分支；跨仓母单联动取消本次拆单中有权限且仍处于准备阶段、无活跃任务/Worktree/签收的子单，其他子单在回执中列明。 |
| `/override-close #ID <理由>` | `owner` | `0` | 紧急 P0 特批关单：打 `override:closed` 并自动新建关联 `type:followup` 遗留走查单 |
| `/pause` | `owner` | `0` | 全局紧急暂停开关，冻结新 AI 任务派发（不丢入队消息、保留 `/status` 探活） |
| `/resume` | `owner` | `0` | 解除全局暂停，按优先级恢复队列派发 |

---

## 五、走查问题前缀与结果状态枚举

### 5.1 多轮打回 Checklist 前缀

> 格式硬规范：`- [ ] [<前缀>-<序号>] <位置/页面> — <客观现象与预期差异>`。全部勾选为 `[x]` 后才允许签收。

| 前缀 | 所属角色 | 适用范围 |
| :--- | :--- | :--- |
| `[UI-N]` | `designer` | 视觉还原、间距/对齐、Token 偏差、多断点与暗黑模式问题 |
| `[QA-N]` | `qa` | 功能回归失败、边界异常、Console/Network 报错 |
| `[ARCH-N]` | `architect` | 越层依赖、契约违背、安全/性能红线阻塞项 |
| `[PM-N]` | `product` | 与 PRD 验收标准不符的业务逻辑缺失 |
| `[SEC-N]` | `security` | 鉴权/隔离越界、注入/逃逸风险、明文密钥/本机路径泄露与安全合规阻断项 |

### 5.2 统一结果状态枚举

| 状态 | 语义 |
| :--- | :--- |
| `PASS` | 真实执行且全部断言/检查通过 |
| `FAIL` | 存在明确阻断或回归失败，禁止推进下一闸门 |
| `BLOCKED` | 受外部前置条件阻断（如 SSO 登录态失效、第三方支付需人工、环境不可达） |
| `STALE` | 上游依赖或目标代码已变更，当前结果/签收已过期，需重新核验 |
| `SKIPPED` | 按规则合法跳过（如无 `ui-change` 标签时跳过 `designer` 走查），严禁将失败或未执行伪报为 `SKIPPED` |

---

## 六、网关错误码与告警码字典

| 错误码 / 告警码 | 触发条件 | 网关响应与 TG 动作 |
| :--- | :--- | :--- |
| `ERR_AUTH_DENIED` | 未授权 TG 用户或 `collaborator` 越权调用写操作/管理指令 | 拒绝执行并记审计日志；`collaborator` 收到权限提示并通知 `owner` 确认 |
| `ERR_QUOTA_EXCEEDED` | `agy server` 返回订阅配额或速率限制 | 暂停受影响队列，TG 秒发告警并提示 `/fallback` 或 `/retry`，严禁静默装死 |
| `ERR_AGY_OFFLINE` | `agy server status` 探活失败或登录态失效 | 尝试自动拉起 1 次；仍失败则在 TG 告警并提示本机检查或重登 `agy login` |
| `ERR_CIRCUIT_OPEN` | 同一问题互审/打回达到 2 轮仍有阻断 | 冻结双方自动派发，输出核心分歧对比摘要 `@owner` 裁决 |
| `ERR_WORKTREE_CONFLICT` | `dev-hotfix` 目标修改文件与 `dev-feature` 脏文件存在交集 | 非 P0 阻断热修并落盘 `~/.agent-memos/<project>.md`；P0 放行并在主开发楼发 `rebase` 提醒 |
| `ERR_SIGNOFF_MISSING` | `qa` 尝试关单时缺失网关内部可信签收记录（绑定 `task_id`、`role`、`deploy_sha`）或存在未勾选 Checklist（不单信可编辑的 GitHub 评论文本） | 拦截关单并列明缺失签收项与对应责任角色 |
| `ERR_SIGNOFF_INVALIDATED` | 已签收工单收到新提交且改动了对应签收域文件（如 UI/样式/Token） | 自动撤销对应 `signoff:*` 标签并打 `STALE` 告警，提示 `@designer` 或 `@architect` 快速复核 |
| `ERR_TIMEOUT` | 等待或执行超时；在 `error.details.timeoutKind` 中强制区分 `WAIT_TIMEOUT` 与 `EXEC_TIMEOUT` | `WAIT_TIMEOUT`（`bridge wait` 超时）**不取消**后台任务，保留收件箱补收；`EXEC_TIMEOUT`（角色执行超时）`killpg` 终止并释放锁、重试 1 次后告警 |
| `ERR_LOCK_BUSY` | 同一 `Issue + 角色` 已有活跃任务持有串行锁 | 拒绝并发重入并写入排队（或返回当前任务 ID 与排队提示），防止并发改写同一文件 |
| `ERR_CONTRACT_INVALID` | 外部输入、Issue 产物索引区、角色输出 JSON 或幂等键载荷不符合契约 Schema | 边界 Fail-Closed 拒绝执行，记录校验失败明细并在 TG 提示修正后重试 |
