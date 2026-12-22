# 多角色 AI 研发协作系统（`role-hub`）产品需求文档（PRD v1.2 最终定稿）

> **状态**：Phase 1 最终定稿（正式定名 **`haigeerlab/role-hub`**，已完成 Codex + Claude Opus 5.5 两轮异构红队审查并全部闭环）。*现网演进注记：已上线 PR `#1`–`#15`（6 角色含只读 `security`、`onboard` 一键接入 + 20 项标准 Labels、桌面端 `role_hub_ticket_create` / `role_hub_tickets`、四级 TG 防刷屏 P0–P3；当前默认不启用 Mobbin）。*
>
> **运行时基线**：`Python >= 3.10`（与 `autopilot` / `arch-harness` / `spec-guard` / `kb` 同栈）· 本机 `agy` CLI（`agy server` 复用订阅额度）· `gh` CLI · Telegram Bot API · GitHub Issue / PR
>
> **交叉索引**：[GLOSSARY.md](./GLOSSARY.md) · [FLOWS-AND-STATES.md](./FLOWS-AND-STATES.md) · [CONTRACTS.md](./CONTRACTS.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [ROLE-HARNESS-SPEC.md](./ROLE-HARNESS-SPEC.md) · [TESTING-STRATEGY.md](./TESTING-STRATEGY.md)

---

## 一、产品愿景、核心痛点与架构原则

### 1.1 背景与核心痛点

单人/小团队软件研发中，人类工程师希望把有限精力集中在 **Tech Lead 拍板、高价值架构/核心实现与最终合并**上，把其他专业职能交给具备明确边界与确定性护栏的 AI Agent 承担。现有工具组合仍存在 4 个断层：

1. **缺乏专业审美与 Token 治理能力的「设计师 Agent」**：纯文本 LLM 出稿易脱离项目现有 UI 体系、缺乏设计 Token 抽象与开发后视觉走查闭环。
2. **缺乏「PR 合入测试环境后的专职回归」闭环**：合前单测无法暴露多 PR 叠加退化、语义覆盖与真实测试环境配置问题，且缺「测试统一终审关单」门禁。
3. **AGY 桌面端与外部协作/多角色之间缺少实时互通**：需求深度梳理与大功能主开发在 AGY 桌面端非常顺畅，但不同 AGY 会话无法直接群聊互通，外部协作者（同事/测试/客户）与出门在外的 Owner 也无法触达本机桌面端，此前只能靠人肉复制粘贴传话。
4. **多角色并行易失控与腐化**：自由群聊会烧爆 Token 陷入商业互吹死循环；超长会话反复原地压缩会导致上下文腐化（Context Rot）；临时 Bug 易打断正在进行的大功能主开发。

### 1.2 三条硬设计原则

1. **主战场不倒退**：产品深度需求共创与大功能主开发继续保留在 **AGY 桌面端**，充分利用桌面端多轮交互与已有插件生态，绝不强塞进聊天软件硬啃。
2. **控制面 / 数据面 / 实时总线分离**：
   - **唯一工单与产物锚点（数据面）**：**GitHub Issue / PR**（所有需求、Bug、产物索引、验收用例、走查清单与签收记录只认一个 `#ID`）。
   - **实时通信与外部入口（实时总线）**：**Telegram 超级群 + Topics**（1 个项目 = 1 个超级群，1 个需求/Bug = 1 个 Topic；提供实时 `@` 交互、群内围观、外部提单、手机遥控）。
   - **调度与执行层（控制面）**：**本机 Python 轻量常驻网关 + `agy server`**（管路由、锁、2 轮熔断、防腐化短命会话、并发队列、限流告警与 GitHub 状态同步）。
3. **可插拔角色与极简护栏**：不推翻现有 `haigeerlab` 插件生态，也不为非开发角色各造一套重型插件仓库；以 **「共享通用底座 + `roles/<role_id>/` 声明式轻量护栏包」** 实现角色可插拔增减。

---

## 二、与现有 `haigeerlab` 生态的松耦合边界

**核心原则**：既有工具与插件 **零破坏、零重写**，通过 CLI / MCP / 纯文本契约按最小权限挂载到对应角色。

| 现有组件 / 工具 | 唯一职责 | 本期改动 | 挂载角色 |
| :--- | :--- | :--- | :--- |
| `autopilot` | 过程治理、Worktree、T4 门禁、PR/CI 闭环 | **零改动** | `developer`（`dev-feature` / `dev-hotfix`）、`architect`（把关 T4） |
| `spec-guard` | 能力图、`spec` / `plan` / `todo` 进度续跑 | **零改动** | `product`、`architect`、`developer`、`qa` |
| `arch-harness` | 分层/结构/演进体检与防偷懒底线传感器 | **零改动** | `architect`（硬核体检仪）、`developer`（提 PR 前自检） |
| `delegate` | 跨厂商异构模型只读红队审查 | **零改动** | `architect`（审 PR / 审方案）、`qa`（审覆盖度）、`product`（高风险 PRD 反方审视） |
| `kb` | 跨项目历史踩坑与技术决策记忆库 | **零改动** | 全角色按需 `kb:ask` 只读检索（沉淀仍需人工拍板） |
| `agent-relay` + `~/.agent-memos/<project>.md` | 跨会话通信参考原语与统一待办/缺陷备忘录 | **零改动** | 全角色（冲突延后 Bug、非阻塞整改单统一落 `~/.agent-memos/<project>.md`） |
| `Stitch MCP` | 设计系统 `DESIGN.md` 抽取、画布生成与精修 | **零改动**（直接调用） | `designer`（出稿/改稿）、`product`（可选草稿线框） |
| `Mobbin MCP` | 真实线上产品页面与交互范式参考检索 | **可选参考（默认不启用）** | `designer`（按需审美参考） |
| `Playwright` / 浏览器自动化 | 隔离沙箱 E2E 回归、多断点实拍与 Console 报错检查 | **零改动**（直接调用） | `qa`（回归测试）、`designer`（视觉走查）、`product`（验收核对） |
| **`role-hub`（本项目）** | **TG ↔ AGY 桌面端 ↔ `agy server` 实时网关 + 角色护栏包 + Issue 签收协议** | **新建独立仓** | 系统底座与非开发角色护栏承载层 |

---

## 三、角色体系、双泳道与权责红线

### 3.1 人类角色：`Owner`（Tech Lead / 最终拍板人）

- 掌控需求范围、设计稿与架构方案最终拍板；
- 审批 T4 高危改动、裁决 **2 轮熔断** 僵局、授权需求取消（`cancelled`）或紧急 P0 特批关单（`/override-close`）；
- 决策是否合并 PR 与生产发版打标（`released:<tag>`）。

### 3.2 现有 6 个 AI 角色矩阵

| 角色 ID | 核心职责 | 读写权限 | 专属工具 | 明确禁区（红线） |
| :--- | :--- | :--- | :--- | :--- |
| `product` | 在 **AGY 桌面端** 与 Owner 深度共创 PRD、低保真原型/交互流与 Given-When-Then 验收标准，挂载至 GitHub Issue 产物索引区 | 仅文档写权（PRD/Issue 索引）；代码只读 | `interview-me`、`spec-guard`、`kb:ask`、PRD 必填校验脚本、只读浏览器 | 不负责视觉配色与高保真美感；不修改业务代码；不关闭 Issue |
| `designer` *(核心补强)* | 读 Issue（PRD + 原型）与项目现有 `DESIGN.md` / `tokens.json` / 组件清单 → 结合设计系统与 Stitch 抽象 Token 出高保真稿（按需辅以参考图）+ 输出《组件映射与 Token 增量表》；测试环境部署后用 Playwright 实拍走查 UI，问题用 `[UI-N]` 清单回贴，全过签收 `signoff:design` | 仅设计文档与 Token/Stitch 画布写权；业务代码只读 | `Stitch MCP`（`design-md`/`explore-designs`/`edit-design`）、`frontend-ui-engineering`、`Playwright` | 严禁脱离项目 Design Token 另造散色；**严禁关闭 Issue**；不改业务代码 |
| `architect` *(只读把关)* | **仅在命中 `needs:arch` 时介入**（API/数据模型变更、跨端共用组件、重依赖、鉴权/状态机/核心性能链路）；开发前产 ADR 与 OpenAPI 契约；提 PR 后用 `arch-harness` + 异构 `delegate` 审查并签收 `signoff:arch` | 仅架构文档与 PR Review 写权；**业务代码严格只读** | `arch-harness`、`delegate`、代码只读检索、`kb:ask` | **不管像素、间距与业务文案**；不越权代写业务代码；不关闭 Issue |
| `developer` *(双泳道)* | 见下表 **3.3 双泳道隔离**：读 Issue 契约与 `data-testid` 约定编码、跑单测与自检、提 PR（**统一写 `Refs #<id>`**） | 独立 Git Worktree 写权（主开发与热修物理隔离） | `autopilot`、`spec-guard`、`agy-fast`、`arch-harness check`、项目构建与测试链 | **绝无权关闭 Issue**；禁止全部开发泳道（`dev-feature` 与 `dev-hotfix`）PR 写 `Closes #<id>`，并由 GitHub 监听兜底重开未授权关单 |
| `qa` *(唯一终审关单人)* | 开发前读 Issue 提前产验收测试矩阵与 `data-testid` 约定；PR 合入测试环境部署后，按 `last_green_sha..deploy_sha` 拉取变更清单，对真实测试环境执行新功能深测 + 全站核心链路 Playwright 回归（含 3 步假阳性自查与隔离测试数据）；发现问题回贴 `[QA-N]` 清单；**仅在回归通过且前置签收标签齐备时关闭工单**并打 `status:ready-for-prod` | 测试计划/E2E 脚本与 Issue 评论/关单写权；业务代码只读 | `Playwright`、隔离测试账号/数据目录、测试反作弊门禁脚本、`gh` CLI | 严禁删测试、改弱断言或将未执行/纯 Mock 报 `PASS`；前置签收未齐备时严禁关单 |
| `security` *(只读安全审计)* | 在命中 `needs:security` 时介入，执行专项安全评审、信任边界与权限/凭据合规核查 | 仅安全评审评论写权；**业务代码严格只读** | 只读代码检索、安全清单校验、`kb:ask` | 不修改业务代码；不替代 `qa` 关闭 Issue |

### 3.3 `developer` 双泳道隔离机制

| 内部泳道 ID | 运行宿主与工作区 | 承接范围 | 冲突与保护规则 |
| :--- | :--- | :--- | :--- |
| `dev-feature` | **AGY 桌面端** + 特性 Worktree（`.worktrees/<repo>/feat-<id>`） | 大功能需求楼开发 | 不被临时 Bug 打断，保持心流与纯净上下文 |
| `dev-hotfix` | 后台网关按需冷启 **短命 Worker** + 干净 `main` Worktree（`.worktrees/<repo>/fix-<id>`） | TG 新开的 Bug 楼（或显式 `@热修开发`） | 改码前强制执行 **文件冲突预判**（两组文件集合就绪起 `<= 3s` 判定完成，模型定位耗时单独观测）：若与 `dev-feature` 脏文件有交集且非线上 P0，禁止硬改，落盘 `~/.agent-memos/<project>.md` 并在 TG 回复排期说明；若是 P0 则优先合入 `main` 并提醒 `dev-feature` 择机 `rebase` |

### 3.4 可插拔角色扩展规范

所有角色统一以声明式配置包存放于 `roles/<role_id>/`，增减角色无需改动网关主干：

- `persona.md`：专业 SOP、评审视角、禁止越界红线（每次冷启原文注入，**永不参与压缩**）。
- `contract.yaml`：输入依赖、产物位置、必填校验规则、允许写入的标签与状态。
- `tools.yaml`：最小权限绑定的 MCP / CLI 工具集与模型/思考等级配置。
- `check.py`（可选）：该角色交稿前必过的确定性门禁脚本（如 PRD 必填章节校验、测试反作弊检查）。

预留后续扩展槽位：`devops`（CI/部署/监控）、`security`（专项安全审计）。

---

## 四、核心用户旅程与端到端闭环

### 4.1 端到端主链路图

```mermaid
flowchart TB
  START(["建标准 GitHub Issue #ID<br/>（打标 needs:qa，按需 ui-change / needs:arch）"])
  PREP["开发前并行准备<br/>• product：挂载 PRD + 低保真原型<br/>• designer(ui-change)：Stitch + Token 出稿<br/>• architect(needs:arch)：ADR + OpenAPI<br/>• qa：提前写验收矩阵 + data-testid"]
  DEV["双泳道开发（写 Refs #ID，禁关单）<br/>• dev-feature（AGY 桌面端特性 Worktree）<br/>• dev-hotfix（后台短命 Worker 干净 main）"]
  ARCH["架构师只读审 PR<br/>（仅命中 needs:arch → signoff:arch）"]
  DEPLOY["合入测试分支 & 部署测试环境完成<br/>（自动打 stage:in-staging）"]
  NOTIFY["TG 群零 Token 播报卡<br/>（列出关联 #ID、命中标签、建议 @角色）"]
  UI["designer 视觉走查<br/>（仅命中 ui-change）"]
  QA["qa 测试环境完整回归<br/>（按 last_green_sha..deploy_sha）"]
  FIX["回贴 [UI-N]/[QA-N] 编号清单<br/>→ @开发 修复并重部署"]
  CLOSE(["前置签收齐备 & qa 回归 PASS<br/>→ qa 正式关闭 Issue #ID<br/>→ 自动打 status:ready-for-prod"])
  REL(["生产发版打标<br/>→ released:<tag> + 生成发版日志"])

  START --> PREP --> DEV
  DEV -->|命中 needs:arch| ARCH --> DEPLOY
  DEV -->|无架构影响| DEPLOY
  DEPLOY --> NOTIFY
  NOTIFY -->|Owner @设计| UI
  NOTIFY -->|Owner @测试| QA
  UI -->|存在未勾选 UI-N| FIX
  QA -->|存在未勾选 QA-N| FIX
  FIX --> DEV
  UI -->|全部通过 signoff:design| QA
  QA -->|全部通过且签收齐备| CLOSE --> REL
```

### 4.2 六大核心场景

1. **常规新功能全闭环（含 `ui-change`）**
   - Owner 在 AGY 桌面端与 `product` 聊透需求，生成 PRD + 低保真原型与验收标准，创建 GitHub Issue `#128`（带 `needs:qa`、`ui-change`，如触及骨架加 `needs:arch`）并填齐产物索引区。
   - 网关按需在 TG 对应 Topic `@designer`（产出 Stitch 设计稿 + Token 增量并挂回 `#128`）与 `@architect`（若命中 `needs:arch`）；随后 `@qa` 读 `#128` 提前写验收用例与 `data-testid` 约定。
   - `dev-feature` 在 AGY 桌面端完成编码、提 PR（写 `Refs #128`）；架构师按需签收 `signoff:arch` 后合并部署测试环境。
   - 网关发出 **零 Token 部署播报卡**，Owner 确认 `@designer @qa`；双方走查通过、签收齐备后，由 `qa` 关闭 `#128` 并贴 `status:ready-for-prod`（该 `deploy_sha` 批次全部必需工单 PASS 后原子推进 `last_green_sha`）。
2. **紧急 Bug 热修与文件冲突分流**
   - Owner 或外部协作者在 TG 群新开 Bug Topic 报障（附日志/截图）。
   - 外部协作者仅触发 `qa` 只读复现、整理 4 段因果链并建 Issue；Owner 确认后才拉起 `dev-hotfix` 泳道（干净 `main` Worktree）。
   - 执行 3 秒文件冲突预判：无交集直接修完提 PR 走回归；撞上 `dev-feature` 脏文件且非 P0 则入 `~/.agent-memos/<project>.md` 延迟合并处理。
   - 全程不打扰 `product`、`designer`（除非触及 UI 文件）和正在忙碌的 `dev-feature`。
3. **AGY 桌面端 ↔ TG 群设计师实时互通（零复制粘贴）**
   - `dev-feature` 开发中遇到样式/Token 疑问，直接调用本地桥接工具将问题发送到对应 TG Topic 并 `@designer`（**快问答模式**：非阻塞等待回信，收到回复自动唤醒桌面端会话继续编码；**长任务模式**：如重画整页稿件，发完即返，完成后 TG 通知并写入待办）。
   - 全程无需人工复制粘贴，且 Owner 在 TG 群内可实时围观双方决议。
4. **架构分流（防架构师成瓶颈）**
   - **必须过架构师**（`needs:arch`）：新增/变更 API 与数据模型、改动跨端共用组件或底层 Design Token、引入三方重依赖、改动鉴权/状态机/核心性能链路。
   - **不经架构师（点对点直通）**：单页像素/间距/配色微调（`designer ↔ developer`）、业务文案微调（`product ↔ developer`）、不改边界的明确 Bug（`qa ↔ developer`）。
5. **多轮打回编号 Checklist 与「签收失效」保护**
   - 走查提问题必须使用编号清单：`- [ ] [UI-1] ...` / `- [ ] [QA-1] ...`；开发修完逐条勾选回应，复查只盯未勾选项，**全部 `[x]` 才允许签收**。
   - `signoff:design` 记录签收时的 Commit SHA；若后续为修逻辑 Bug 新推代码且 **改动了前端 UI/样式文件**，网关自动撤销 `signoff:design` 并置为告警（`ERR_SIGNOFF_INVALIDATED`），提示 `@designer` 快速复核；纯后端/工具改动则保留原签收，不重复消耗 Token。
6. **非正常关单出口与生产发版追踪**
   - **无效 / 重复 / 非 Bug**：开发无权自关，须由 `qa` 或 `Owner` 确认后贴 `invalid` / `duplicate` 关闭。
   - **需求取消**：仅 `Owner` 有权贴 `cancelled` 强行关单并回收 Worktree/分支。
   - **紧急 P0 特批上线**：仅 `Owner` 可执行 `/override-close` 特批关单，网关自动创建关联的「事后补走查」遗留 Issue，绝不留黑账。
   - **发布状态衔接**：测试关单打 `status:ready-for-prod`；生产打 Tag 发版时，脚本将包含的 Issue 替换为 `released:<tag>` 并自动汇总发版日志。

---

## 五、五大非功能与生产级工程红线

### 5.1 省 Token 与防刷屏

- **默认全员静音**：无 `@` 或明确系统唤醒事件时，0 进程常驻、0 Token 消耗。
- **零 Token 自动化**：测试环境部署播报卡、每日沉底工单巡检、`/status` 探活指令均纯程序执行（仅调 `gh` / 本地状态库），不调用 LLM。
- **2 轮熔断**：同一问题在任意两角色间互审/打回达 **2 轮** 仍有阻断，网关强制冻结并置 `ERR_CIRCUIT_OPEN`，在 TG 输出核心分歧摘要 `@Owner` 裁决。
- **模型分层与并发限流**：日常澄清/摘要走低耗快模型，架构把关与核心开发走旗舰高思考模型；全局并发队列上限默认 `2–3`；测试环境短时连续合入多个 PR 时执行 **合批防抖**（抢占取消旧轮次，合并跑最新 SHA）。

### 5.2 防上下文腐化（Context Rot）

- **身份常驻 ≠ 会话常驻**：TG 群里角色头像永远在线，但底层 **严禁维护永久挂起的长对话**。
- **1 Issue = 1 独立短命会话**：需求关闭或归档后立即销毁关联会话 ID，绝不跨需求复用。
- **强制落盘重启（Flush & Fresh Restart）**：单会话超过阈值（默认 **12–15 轮**）时，**禁止原地反复压缩**；先将当前决议/进度刷新到 Git 产物或 `todo.md`，随后销毁旧会话并冷启 0 历史新会话读取最新磁盘真相继续。
- **三层外置记忆**：① 不可变 DNA 层（`persona.md` + `CONSTRAINTS.md`，每次冷启原文注入）；② 仓库真相层（GitHub Issue 索引区 + PRD/ADR/Token/测试报告）；③ 跨项目经验层（`kb:ask` 按需检索）。

### 5.3 安全与权限边界

- **TG User ID 三级白名单**：
  - `owner`：全权限（拍板、触发改码、T4 审批、`/override-close`、`/cancel`）。
  - `collaborator`：只读查询 + 报 Bug / 提需求 + 触发 `qa` 只读复现与建 Issue；**严禁直接触发改代码、合 PR 或关单**（写操作必停待 `owner` 确认）。
  - `ignored`：未授权账号静默丢弃并记录 `ERR_AUTH_DENIED` 审计日志。
- **V1 单 Bot 优先 + 预留分角色头像**：规避 TG 官方「Bot 互不可见」限制，**V1 Pilot 阶段先用 1 个统一 TG Bot + 角色显示名前缀**（如 `【设计师】`），配置 Schema 预留可选分角色发声 Bot Token 映射，跑通后再按需启用多头像；角色间交接全部走网关内部事件总线，**物理杜绝 Bot 互刷死循环**。
- **执行隔离与密钥纪律**：同一 `Issue + 角色` 强制加串行锁（防止并发写坏同一文件）；所有后台 Worker 强制 **独立 Worktree + 随机空闲端口 + 独立临时/Mock 数据**；TG Token 与敏感凭据只走环境变量或系统钥匙串，严禁入仓或打日志。

### 5.4 AGY 订阅稳定运行与离线容灾

- **订阅计费路径锁定**：统一通过本机 `agy --server -p ... --output-format stream-json`（按需配 `--json-schema`、`--mode plan`、`--sandbox`、`--print-timeout`）**复用 AGY 订阅额度**；不使用走独立 API Key 计费的 Python SDK。
- **常驻保活与健康巡检**：网关由 macOS `launchd` 托管崩溃秒重启；**调用触发发现 `agy` 离线/限流时 `< 10s` 秒级在 TG 告警**（报 `ERR_QUOTA_EXCEEDED` 并提供 `/fallback` / `/retry`），空闲周期后台本地 `agy server status` 探活周期 `<= 60s`，绝不静默卡死。
- **离线补收（平台边界内）**：网络抖动或主机短暂休眠恢复后，按 Bot 级 `tg_last_update_id` 自动补收 **Telegram 平台实际保留窗口内** 的未读 `@` 消息（幂等去重）；推荐部署于常开不休眠主机。

### 5.5 多项目隔离与真相文档收敛

- **1 项目 = 1 TG 超级群 + 1 主仓库 + 独立记忆上下文**；全局角色模板只维护一份，按项目配置动态绑定，空闲项目零资源占用。
- **过程文档 vs 现行真相文档分离**：过程产物按 `#ID` / `REQ-ID` 归档；每次需求关单收口时，将生效增量同步合回仓库唯一主真相文件（`DESIGN.md`、`tokens.json`、`ARCHITECTURE.md`、`CONSTRAINTS.md`），防止需求积压后新会话迷失。

---

## 六、V1 范围、明确不做（V2 Backlog）与验收标准

### 6.1 V1 范围（MVP 必做，5 块核心能力）

1. **GitHub Issue 统一契约与签收门禁**：标准 Issue 模板（含产物索引区）、唯一标签体系、`Refs #ID` 与测试统一终审关单校验。
2. **本机 Python 实时桥接网关**：TG V1 单主 Bot + 角色显示名前缀（预留分角色 Token）、三级白名单、Topic 分流、`agy server` 短命会话调度、防腐化重启、2 轮熔断、`/status` 探活与零 Token 部署播报/每日巡检。
3. **AGY 桌面端桥接接口**：CLI/MCP 桥接工具，支撑快问答（自动唤醒）与长任务（发完即返）双向实时互通。
4. **双泳道开发与冲突预判**：`dev-feature` 与 `dev-hotfix` 物理隔离、文件冲突预判（文件集合就绪起 `<= 3s`）与独立端口/数据隔离。
5. **专业角色护栏包（V1 启用 6 角色：`product` / `designer` / `architect` / `dev-hotfix` / `qa` / `security`）**：打通 Stitch Token 工作流、Playwright 视觉走查、`last_green_sha` 测试环境回归与 3 步假阳性自查。

### 6.2 明确不做（V2 Backlog）

| 延后项 | 推迟理由 |
| :--- | :--- |
| 飞书 / 企业微信 / Slack 多 IM 适配器 | V1 先用免公网、支持 Topics 的 TG 跑通全部闭环，避免过早抽象多端差异 |
| 自建 Web 可视化管理后台 | V1 用 GitHub Issue/PR 页面 + TG `/status` 已完全满足人机共看 |
| 跨多仓库自动联动编排与联合合并 | V1 先跑通单主仓完整闭环，多仓联动待协议验证稳定后扩展 |
| 上游 PRD/设计变更自动跨文档 `STALE` 级联传播 | V1 先通过 Issue 索引 SHA 与 UI 签收失效保护覆盖最高频风险 |
| 全自动生产环境部署流水线 | 生产发布保留人工拍板与现有 `solo-release`/Tag 机制，降低 V1 风险面 |
| `devops` 专属护栏包 | 待核心 6 角色跑顺后，按统一 `roles/<role_id>/` 规范插拔挂载（`security` 已提前于 V1 启用） |

### 6.3 V1 可验证验收标准（Success Criteria）

1. **端到端闭环实证**：在首号试验田项目中跑通 1 个含 `ui-change` 的真实需求 Issue，完整经历建单 → 设计出稿 → 提前用例 → 开发提 PR（`Refs #ID`）→ 部署测试环境 → 零 Token 播报 → 设计签收 `signoff:design` → 测试回归通过并关单打 `status:ready-for-prod`。
2. **双泳道零打扰实证**：`dev-feature` 持有未提交脏文件期间，TG 新 Bug Topic 触发 `dev-hotfix` 成功在独立 Worktree 与随机端口修复不冲突，且撞同文件场景能准确拦截并落盘 `~/.agent-memos/<project>.md`。
3. **实时桥接零复制实证**：从 AGY 桌面端发出 1 次设计快问答，经 TG 群转发并由后台 `designer` 处理回复后，自动唤醒原桌面端会话收到答案，全程无需人工复制粘贴。
4. **防腐与省 Token 实证**：连续无 `@` 静默 24 小时 Token 消耗为 `0`；模拟互审第 2 轮仍阻断时准确触发 `ERR_CIRCUIT_OPEN`；模拟单会话达轮次阈值时准确执行落盘重启（更换新会话 ID）。
5. **权限与签收红线实证**：非 `owner` 账号尝试在 TG 触发改码/关单被 `ERR_AUTH_DENIED` 拦截；前置 `signoff:design` 未齐备或失效时，`qa` 无法关闭 Issue；开发提 PR 含 `Closes #ID` 被门禁提醒/拦截。
6. **异常可观测实证**：调用时遇到 `agy server` 离线或限流，TG 群在 **`< 10s`** 内收到明确告警码与恢复指令（空闲周期后台探活 `<= 60s`），`/status` 返回准确状态。

---

## 七、Phase 1 已拍板决议（已定稿）

以下决议已锁定，作为 Phase 2–6 的输入基线：

1. **最终项目 / 仓库命名**：正式定名为 **`haigeerlab/role-hub`**。
2. **测试环境部署完成触发方式**：采用 **方案 C**（V1 同时支持手动 `/deployed #ID <sha>` 与 GitHub Actions 部署 Workflow 绿灯轮询，零公网依赖）。
3. **V1 首号试验田项目**：先以**独立轻量验证仓（Pilot 仓）**（含 2 页 UI + `DESIGN.md` + `tokens.json` + Playwright）跑通完整端到端闭环，零事故后再接入真实业务前端仓。
4. **两轮红队审查闭环锁定**：
   - V1 减法：Pilot 先用**单 TG Bot + 角色显示名前缀**、桥接**仅实现 Unix Domain Socket**、角色采用**启动静态注册表**；
   - 安全与持久化底线：角色子进程隔离（空 `GH_CONFIG_DIR` + 只读 token + `bridge.sock` per-client 令牌 + 沙箱拒访 `~/.role-hub/`）、SQLite `issue_closures` 关单授权记录兜底、`deploy_sha` 批次继承与 `(pgid, proc_start_time, cmd_fingerprint)` 防误杀；
   - 建仓初期先跑完 **Gate-0 三项最小实证**（`agy` 无头调用/隔离与计费、桌面端自动唤醒与取消、TG 可见性与 Actions 部署字段）。
