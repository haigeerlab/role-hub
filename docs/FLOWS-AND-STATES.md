# `role-hub` 状态机与异常恢复规范（FLOWS-AND-STATES v1.2 最终定稿）

> **状态**：Phase 2 最终定稿（已完成 Codex + Claude Opus 5.5 两轮红队审查闭环；所有角色 ID、标签名、指令与错误码严格对齐 [GLOSSARY.md](./GLOSSARY.md)）
>
> **交叉索引**：[PRD.md](./PRD.md) · [GLOSSARY.md](./GLOSSARY.md) · [CONTRACTS.md](./CONTRACTS.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [ROLE-HARNESS-SPEC.md](./ROLE-HARNESS-SPEC.md) · [TESTING-STRATEGY.md](./TESTING-STRATEGY.md)

---

## 一、GitHub Issue 主生命周期状态机

### 1.1 状态转移图

```mermaid
stateDiagram-v2
  [*] --> Prep: "建单 (type:* + needs:qa)"
  Prep --> InDev: "准备齐备，进入双泳道开发"
  InDev --> InDev: "PR 命中 needs:arch → architect 签收 signoff:arch"
  InDev --> InStaging: "PR 合并 & 部署测试环境完成"
  InStaging --> ChangesRequested: "存在未勾选 [UI-N] 或 [QA-N]"
  ChangesRequested --> InDev: "developer 修复并重提 PR (Refs #ID)"
  InStaging --> ReadyForProd: "前置签收齐备 & qa 回归 PASS 关单"
  ReadyForProd --> Released: "生产发版打标 (released:<tag>)"
  Released --> [*]

  Prep --> InvalidOrDup: "qa / owner 确认为无效或重复"
  InDev --> InvalidOrDup: "qa / owner 确认为无效或重复"
  Prep --> Cancelled: "owner 执行 /cancel"
  InDev --> Cancelled: "owner 执行 /cancel"
  InStaging --> Cancelled: "owner 执行 /cancel"
  ChangesRequested --> Cancelled: "owner 执行 /cancel"
  InStaging --> OverrideClosed: "owner 执行 /override-close"
  ChangesRequested --> OverrideClosed: "owner 执行 /override-close"
  InvalidOrDup --> [*]
  Cancelled --> [*]
  OverrideClosed --> [*]
```

### 1.2 完整状态转移真值表

> **阶段标签互斥硬约束**：任意 Open Issue 同一时刻**仅允许存在 1 个 `stage:*` 标签**；每次阶段转移（含打回至 `stage:changes-requested`）必须原子移除旧 `stage:*` 后再添加新 `stage:*`。

| 当前状态 | 触发事件 | 允许执行者 | 前置守卫条件 | 目标状态 | 标签与副作用 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `(新建)` | 创建标准 Feature / Bug / Chore 单 | `owner`、`product`、`qa`、`collaborator`（经网关建 Bug 单） | 符合 Issue 模板且含 1 个互斥 `type:*` 标签 | `stage:prep` | 自动补 `needs:qa`；涉前端加 `ui-change`；涉骨架加 `needs:arch` |
| `stage:prep` | 准备产物挂载齐备，开工编码 | `owner`（`dev-feature`）、网关经 `owner` `/approve`（`dev-hotfix`） | 产物索引区必填项就绪（Bug 单需含 4 段因果链；`ui-change` 需含 `design_canvas`/`design_doc`；`needs:arch` 需含 `adr`） | `stage:in-dev` | 替换 `stage:*` → `stage:in-dev`；记录泳道与分支名 |
| `stage:in-dev` | 关联 PR 提审且命中 `needs:arch` | `architect` | `arch-harness` 与异构 `delegate` 无阻断，无未勾选 `[ARCH-N]` | `stage:in-dev` | 写入网关可信 `signoffs` 记录（绑定 `task_id` 与 SHA），贴 `signoff:arch` 并写镜像注释行 |
| `stage:in-dev` | PR 合并至测试分支且部署完成 | 网关（Actions 绿灯轮询）或 `owner`（`/deployed #ID <sha>`） | 批次幂等键 `deploy:<repo>:<deploy_sha>` 建立批次并记录关联 Issue 集合（逐单独立处理）；**若含 `needs:arch`，当前待合入版本必须已具备网关可信 `signoff:arch`**；PR 正文使用 `Refs #ID`（无 `Closes #ID`） | `stage:in-staging` | 替换 `stage:*` → `stage:in-staging`；绑定不可变 `deploy_sha` 与 `generation`；发 TG 零 Token 播报卡 |
| `stage:in-staging` | `designer` 走查发现 UI 问题 | `designer` | 仅当含 `ui-change`；评论含至少 1 条 `- [ ] [UI-N]`；校验 `generation == current_generation` | `stage:changes-requested` | 撤销 `signoff:design`（若有）；替换 `stage:*` → `stage:changes-requested`；TG 提醒 `@developer` |
| `stage:in-staging` | `qa` 回归发现功能/环境问题 | `qa` | 已通过 3 步 Flaky Triage；评论含至少 1 条 `- [ ] [QA-N]`；校验 `generation == current_generation` | `stage:changes-requested` | 撤销 `signoff:qa`（若有）；替换 `stage:*` → `stage:changes-requested`；TG 提醒 `@developer` |
| `stage:in-staging` | `product` 复核发现 PRD 验收差异 | `product` | 存在未勾选 `- [ ] [PM-N]`（由网关写入 SQLite Checklist 账本；全部 `[x]` 由 `product` 复核清零） | `stage:changes-requested` | 替换 `stage:*` → `stage:changes-requested`；TG 提醒 `@developer` |
| `stage:changes-requested` | `developer` 完成修复并重提 PR | `dev-feature` / `dev-hotfix` | 逐条回应对应 `[UI-N]`/`[QA-N]`/`[PM-N]` 并请求原角色复核（勾选态以网关 SQLite 记录为准） | `stage:in-dev` | 替换 `stage:*` → `stage:in-dev`；执行签收失效检测 |
| `stage:in-staging` | `designer` 视觉走查全部通过 | `designer` | 仅当含 `ui-change`；SQLite Checklist 无未勾选 `[UI-N]`；校验 `generation == current_generation` | `stage:in-staging` | 写入网关可信 `signoffs` 记录（绑定 `task_id` 与 `deploy_sha`），贴 `signoff:design`；**禁止关单** |
| `stage:in-staging` | `qa` 回归通过并请求关单（两步原子流程） | `qa` | Step 1：针对当前 `deploy_sha` 回归 `PASS`（且 `generation` 未过期）→ 网关写入可信 `signoff:qa` 记录并贴标；Step 2：满足 **2.1 关单硬守卫公式**（SQLite Checklist 无未勾选 `[QA-N]`/`[UI-N]`/`[ARCH-N]`/`[PM-N]`） | `CLOSED` + `status:ready-for-prod` | 写入 SQLite `issue_closures` 授权记录；贴 `status:ready-for-prod`；销毁该单全部短命会话 ID；**不在此处推进全局 `last_green_sha`** |
| `(项目级批次)` | 最新 `generation` 批次全部必需工单均已 PASS（**继承此前已 PASS 且未失效的工单结论**，已关单工单由全站冒烟覆盖） | 网关 | 无未决/FAIL/BLOCKED 工单，且 `generation == current_generation` | 推进回归基线 | 原子更新 `last_green_sha = deploy_sha` |
| `CLOSED (status:ready-for-prod)` | 生产版本打 Tag 发版 | `owner` / 发版脚本 | Tag 构建与发布完成 | `CLOSED` + `released:<tag>` | 移 `status:ready-for-prod` → 加 `released:<tag>`；归档至发版日志 |
| 任意 Open 状态 | 确认无效 / 重复单 | `qa` / `owner` | `duplicate` 必须评论指向主单 `#ID` | `CLOSED` + `invalid`/`duplicate` | 贴对应标签并销毁关联短命会话 ID |
| 任意 Open 状态 | 需求中途取消 | 仅 `owner`（`/cancel #ID`） | 通过 TG `owner` 白名单校验；待回收 Worktree 必须在 SQLite 登记且通过路径三校验与 Git 归属验证 | `CLOSED` + `cancelled` | 终止活跃任务、仅安全回收已验证受管 Worktree/临时分支、销毁会话 ID |
| `stage:in-staging` / `stage:changes-requested` | 线上 P0 特批上线 | 仅 `owner`（`/override-close #ID <理由>`） | 附非空特批理由且工单带有仅 `owner` 可设的 **`priority:p0`** 标签 | `CLOSED` + `override:closed` | 自动创建关联 `type:followup` 遗留走查单并指回原标签（如 `ui-change`） |

---

## 二、签收门禁矩阵与「签收失效」流转

### 2.1 `qa` 关单硬守卫公式

`qa` 发起关闭 Issue 前，网关按确定性代码逐项核验，**任一条件不满足立即拦截并上报 `ERR_SIGNOFF_MISSING`**：

1. **基础必过**：当前 Issue 存在网关可信 `signoff:qa` 记录（由刚通过的 `deploy_sha` 回归任务写入且 `generation` 未过期）且 **SQLite Checklist 账本中** 不存在未勾选 `[QA-N]` 与 `[PM-N]`（GitHub 评论仅作可读镜像，防篡改）。
2. **UI 条件**：若含 `ui-change`，必须存在有效（未失效）且可信的 `signoff:design` 且 SQLite 无未勾选 `[UI-N]`。
3. **架构条件**：若含 `needs:arch`，必须存在有效（未失效）且可信的 `signoff:arch` 且 SQLite 无未勾选 `[ARCH-N]`。
4. **PR 关联与关单兜底**：`dev-feature` 与 `dev-hotfix` 均不得通过 `Closes #ID` / `Fixes #ID` / `Resolves #ID` 或平台自动关单机制提前关闭工单；GitHub 轮询监听关单事件时，**必须命中 SQLite `issue_closures` 网关关单授权记录**，否则一律自动重开并恢复 `stage:in-staging` 与告警。

### 2.2 签收失效检测流转

每次与 Issue 关联的 PR 新增提交或测试分支合入新提交时，网关对已存在的每个 `signoff:*` 标签执行增量变更域比对：

1. 从本地 SQLite `signoffs` 表读取该角色最新一条可信签收的 `signoff_sha`（GitHub 评论标记行仅作可读镜像，不作信任依据）。
2. 执行 `git diff --name-only <signoff_sha>..<target_sha>`（测试环境以不可变 `deploy_sha` 为准，PR 阶段以 PR head SHA 为准）获取变动文件列表。
3. 对照项目 `projects.yaml` 配置的域路径通配符匹配：
   - **`signoff:design`**：匹配 `ui_globs`（如 `**/*.tsx`、`**/*.css`、`**/tokens.json`、`DESIGN.md`）。命中则**自动撤销 `signoff:design`**、发送 `ERR_SIGNOFF_INVALIDATED` 至 TG 并置状态提示 `STALE`（需 `@designer` 快速复核）；未命中则保留原签收（纯后端/工具改动不重复烧 Token）。
   - **`signoff:arch`**：匹配 `arch_globs`（如 `package.json`、`**/openapi.yaml`、`**/schema/**`、`CONSTRAINTS.md`）。命中则撤销 `signoff:arch` 并提示 `@architect` 复核。
   - **`signoff:qa`**：任意合入本单的新代码提交均令既有 `signoff:qa` 失效，必须重跑对应回归。

---

## 三、双泳道开发与 3 秒文件冲突预判时序

```mermaid
sequenceDiagram
  autonumber
  participant U as "TG 用户 (owner / collaborator)"
  participant G as "本地网关 (role-hub)"
  participant Q as "qa (只读复现)"
  participant DF as "dev-feature (桌面端脏工作区)"
  participant DH as "dev-hotfix (后台干净 main Worktree)"
  participant M as "~/.agent-memos/<project>.md"

  U->>G: "在 TG 新 Bug Topic 发障情并 @developer"
  G->>G: "校验白名单与幂等键 tg:<chat>:<msg>"
  alt collaborator 身份
    G->>Q: "冷启短命会话：只读复现 + 整理 4 段因果链"
    Q-->>G: "回传根因摘要并建 GitHub Bug Issue #ID"
    G-->>U: "回复已受理 (#ID) 并 @owner 等待 /approve"
    U->>G: "owner 回复 /approve #ID"
  else owner 身份
    G-->>U: "秒回已受理，进入热修预检"
  end

  G->>DH: "冷启干净会话，仅做只读定位（输出拟修改文件清单）"
  G->>DF: "执行 git status --porcelain 读取脏文件集合"
  G->>G: "计算文件交集 (<= 3 秒)"

  alt 无交集
    G->>DH: "派生独立 Worktree + 随机端口，修复并提 PR (Refs #ID)"
    DH-->>G: "返回 PR 链接与自检实证"
    G-->>U: "TG 播报热修 PR 就绪"
  else 有交集 且 无 priority:p0
    G->>M: "写入待办条目 (含来源、Issue #ID、冲突文件清单)"
    G-->>U: "报 ERR_WORKTREE_CONFLICT：已转存备忘录待主开发收尾处理"
  else 有交集 且 含 priority:p0
    G->>DH: "按 P0 高优独立修复并合入 main"
    G-->>DF: "主开发需求楼发送 rebase 提醒"
    G-->>U: "TG 播报 P0 热修完成并已通知 dev-feature"
  end
```

---

## 四、测试环境合后专职回归与合批防抖流转

```mermaid
flowchart TB
  T1["触发源 A：GitHub Actions 部署 Workflow 绿灯"]
  T2["触发源 B：owner 发送 /deployed #ID sha"]
  IDEM["批次幂等占坑 (request_hash 仅覆盖 repo + deploy_sha)"]
  DEB["60s 合批防抖窗口（新 deploy_sha 递增 generation 并抢占取消旧回归）"]
  DIFF["变更算账：git log last_green_sha..deploy_sha 合并写入批次 Issue 集合"]
  CARD["TG 发出零 Token 部署播报卡（列齐 #ID、命中标签、建议 @角色）"]
  PING["owner 在 TG 点名 @qa / @designer"]
  RUN["qa 在隔离环境运行新功能深测 + 全站冒烟回归"]
  TRIAGE["3 步 Flaky Triage：1) 重跑 1 次排抖动；2) 排旧用例过期；3) 真 Bug 提 [QA-N]"]
  PASS["单工单关单 + issue_closures；最新批次全 PASS（继承未失效结论）才推 last_green_sha"]
  FAIL["保持 last_green_sha 不变；回贴 [QA-N] 并定位疑似源头 PR"]

  T1 --> IDEM
  T2 --> IDEM
  IDEM --> DEB --> DIFF --> CARD --> PING --> RUN --> TRIAGE
  TRIAGE -->|PASS| PASS
  TRIAGE -->|FAIL| FAIL
```

关键边界说明：

- **批次继承与绝不静默推进 `last_green_sha`**：单工单 PASS 关单不直接推进全局指针；新 `deploy_sha` 批次**继承此前已 PASS 且未失效的工单结论**（已关单工单由全站冒烟覆盖），**仅当最新 `generation` 批次全部必需工单均已 PASS** 才原子推进 `last_green_sha = deploy_sha`；任一 `FAIL`/`BLOCKED` 均保留原值。
- **抢占取消与代次保护**：每轮回归绑定不可变 `(deploy_sha, generation)`；若旧回归仍在执行中且检测到更新的 `deploy_sha` 完成防抖窗口，网关递增 `generation` 并终止旧子进程，任何签收、关单或基线推进提交前均校验 `generation == current_generation`，**过期结果一律丢弃禁止落库**。
- **零 Token 原则**：从触发检测到 TG 发出部署播报卡，全程仅执行 `gh` / `git` / SQLite 操作，Token 消耗恒为 `0`。

---

## 五、AGY 桌面端 ↔ TG 群实时桥接时序（双模式）

| 模式 | 适用场景 | 交互时序 | 超时与兜底 |
| :--- | :--- | :--- | :--- |
| **`sync_wait`（快问答）** | 开发中向 `designer` 询问 Token/间距/交互细节，或向 `architect` 确认小边界 | 1) 桌面端调 `role-hub-bridge send --mode sync_wait --idempotency-key <key>` → 2) 网关转 TG `@<role>` 并唤醒短命会话 → 3) 桌面端立即在后台挂 `role-hub-bridge wait --task-id <id> --timeout 180` → 4) 目标角色处理完写入本地收件箱并同步回复 TG → 5) `wait` 立即退出并输出 JSON，触发 AGY Reactive Wakeup 自动唤醒桌面端（**Day-0 实证 `G0-2` 核验后固化**） | 等待超时返回 `ERR_TIMEOUT`（`details.timeoutKind = "WAIT_TIMEOUT"`），**不取消**后台任务，桌面端不丢消息，后续可凭 `inbox` 补收；主动终止客户端后的服务端行为同样在 `G0-2` 中核验固化 |
| **`async_fire`（长任务）** | 请求 `designer` 重画整页设计稿、请求 `qa` 跑完整测试回归 | 1) 桌面端调 `role-hub-bridge send --mode async_fire` 立刻拿到 `task_id` 返回 → 2) 桌面端继续处理不相关工作 → 3) 后台完成落盘 Git + 回复 TG `@owner` + 写本地收件箱 → 4) 桌面端按需调 `role-hub-bridge inbox --unread-only` 拉取结论 | 若任务失败，收件箱与 TG 同步落明确错误码（`ERR_QUOTA_EXCEEDED` / `ERR_TIMEOUT` 等） |

---

## 六、防腐化重启、2 轮熔断与故障恢复矩阵

### 6.1 短命会话防腐化生命周期

1. **隔离粒度**：会话 key 固定为 `(project_id, issue_id, role_id)`，严禁跨 Issue 或跨项目复用。
2. **轮次阈值**：SQLite 记录 `turn_count`；当 `turn_count >= 12`（硬上限 `15`）时，网关在下次调用前强制执行 **落盘重启（Flush & Fresh Restart）**：
   - 若上一轮尚有未写入文件的草稿/结论，先发 1 条精简收尾指令要求角色刷新到 Git 产物或 `todo.md`；
   - 随即置旧 `conversation_id` 为 `retired` 并清空活跃指针；
   - 新任务冷启 **0 历史新会话**，仅注入 `persona.md` + `CONSTRAINTS.md` + Issue 产物索引区指向的最新文件。
3. **关单即毁**：Issue 关闭（正常关单或 `cancelled` / `invalid` / `duplicate` / `override:closed`）时立即清理活跃会话指针。

### 6.2 2 轮熔断状态规则

- 计数维度：`(project_id, issue_id, pair_key)`，其中 `pair_key` 为有序角色对（如 `designer:developer`、`qa:developer`、`architect:developer`）。
- 每当针对当前未解决问题的打回重新提交仍被判定为 `FAIL`（存在阻断），`round_count += 1`；**一旦该 `(project_id, issue_id, pair_key)` 复核 `PASS`，立即重置 `round_count = 0`**，避免不连续历史失败误触发熔断。
- 当 `round_count >= 2` 时，网关立即置状态为熔断、报 **`ERR_CIRCUIT_OPEN`**，拒绝继续自动派发，并在 TG 群输出《双方核心分歧 5 行摘要》`@owner` 裁决。
- 仅 `owner` 回复 `/approve #ID`（并附裁决意见）后，网关方可重置 `round_count = 0` 并恢复派发。

### 6.3 故障与离线恢复矩阵

| 场景 / 错误码 | 自动恢复动作 | 仍失败时的 TG 显式告警与人工出口 |
| :--- | :--- | :--- |
| `ERR_QUOTA_EXCEEDED` | 暂停受影响模型队列，保留待处理任务不丢弃 | 秒发告警并列明 `/fallback`（切低耗模型）与 `/retry`（等额度恢复后重试） |
| `ERR_AGY_OFFLINE` | 调用时发现离线 **`< 10s` 秒级告警**并尝试拉起 1 次；空闲周期后台探活 `<= 60s` | 告警提示检查本机进程或执行 `agy login` 刷新登录态 |
| `ERR_TIMEOUT`（`EXEC_TIMEOUT`） | `killpg` 终止超时子进程、释放串行锁，自动重试 1 次 | 告警并附失败任务 ID，提示人工拆小任务或 `/retry`（`WAIT_TIMEOUT` 不取消后台任务，仅引导查 `inbox`） |
| `ERR_LOCK_BUSY` | 不抢占正在运行的同一 `(Issue, 角色)` 任务；最多排队 `1` 条最新合并请求 | 提示当前运行中任务 ID 与排队位置 |
| `ERR_CONTRACT_INVALID` | 边界直接 Fail-Closed 拒绝，不落库脏状态 | 返回具体缺失/非法字段名，提示修正后重新提交 |
| 崩溃重启恢复 `IN_PROGRESS` | `role-hubd` 启动时核验 `(pgid, proc_start_time, cmd_fingerprint)` **三项全一致才 `killpg`**（不一致仅清记录不发信号防 PID 复用误杀），随后统一将未完成任务复位为 `FAILED_RETRYABLE` 重入 | 重入仍失败时告警并列明受影响任务 ID |
| 主机休眠 / 断网恢复 | 持久化 **Bot 级** `tg_last_update_id`（先入队再推游标），重连后补收 **TG 平台实际保留窗口内** 的未读 `@` 消息 | 在 TG 报一条恢复摘要（离线时长 + 补收消息数）；零 Token `/status` 可随时确认 |
