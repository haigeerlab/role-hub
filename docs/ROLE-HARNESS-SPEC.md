# `role-hub` 可插拔角色护栏包规范（ROLE-HARNESS-SPEC v1.2 最终定稿）

> **状态**：Phase 3 最终定稿（已完成 Codex + Claude Opus 5.5 两轮红队审查闭环；所有角色 ID、标签名、前缀与错误码严格对齐 [GLOSSARY.md](./GLOSSARY.md)）
>
> **交叉索引**：[PRD.md](./PRD.md) · [GLOSSARY.md](./GLOSSARY.md) · [FLOWS-AND-STATES.md](./FLOWS-AND-STATES.md) · [CONTRACTS.md](./CONTRACTS.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [TESTING-STRATEGY.md](./TESTING-STRATEGY.md)

---

## 一、角色护栏包通用协议与代执行闭环

### 1.1 标准包结构

每个角色在 `roles/<role_id>/` 下固定由 **4 个极薄文件** 组成，零框架重依赖：

| 文件 | 职责 | 约束 |
| :--- | :--- | :--- |
| `persona.md` | 角色专业 SOP、评审视角、交付标准与明确禁区 | 简洁可执行；每次冷启**原文注入，永不参与上下文压缩** |
| `contract.yaml` | 触发标签、输入/输出产物索引字段、允许请求的签收/标签与禁用动作 | Schema 严格遵循 [CONTRACTS.md](./CONTRACTS.md) 4.3 节 |
| `tools.yaml` | `agy` 运行模式、沙箱开关、模型分层、思考深度、超时、轮次阈值与 MCP/CLI 白名单 | 遵循最小权限原则 |
| `check.py` | 交稿前必过的确定性门禁脚本（纯 Python 标准库，无 LLM） | 输入为 `role_result.json` 与工作区路径，退出码 `0` 放行 / `1` 拦截并报具体原因 |

### 1.2 确定性 4 段上下文拼装顺序

网关每次冷启或续接角色会话时，**严禁将整群聊天记录灌入上下文**，严格按以下 4 段顺序拼装 Prompt：

1. **不可变 DNA 段**：`roles/<role_id>/persona.md` 全文 + 目标仓库 `CONSTRAINTS.md`（若存在）。
2. **结构化任务载荷段**：通过校验的 GitHub Issue 产物索引区 YAML + 当前触发消息 + 关联 PR 编号/Commit SHA（不超过必要范围）。
3. **契约与输出约束段**：`contract.yaml` 允许动作范围 + 强制遵循 `role_result.schema.json` 输出。
4. **按需历史经验指引**：提示角色遇到不确定的历史坑点时调用 `kb:ask` 检索（而非预先硬塞全量文档）。

### 1.3 「提意图 → 硬门禁 → 网关代执行」三段式闭环

```text
[1] 角色在受限沙箱执行（空 GH_CONFIG_DIR + 只读 token + 沙箱拒访 ~/.role-hub/ + 无 per-client socket 令牌），仅输出 role_result.json
       │
       ▼
[2] 网关调用 roles/<role_id>/check.py（确定性静态/独立实证校验）
       ├── FAIL → 打回同任务记录具体缺陷（计入轮次/熔断控制），严禁写入 GitHub 签收
       └── PASS
              │
              ▼
[3] 网关 core/ 校验 allowed_write_labels、forbidden_actions、generation 与关单硬守卫
       └── 通过后由网关写入本地可信 signoffs 并通过 adapters/github.py 写镜像评论/标签（写 outbox_events 同步 TG）
```

---

## 二、核心护栏包 1：`roles/designer/`（专业设计师 Agent）

> 定位：解决「纯文本 AI 审美塑料、脱离项目 Token 体系、无真实视觉走查」的核心痛点。

### 2.1 五步标准设计作业流

1. **产品视角与模式锚定（按需 `catalog/` 速查卡）**：接到含 `ui-change` 的 Issue 后，先在 `03-design.md` 顶部写出 6 行 Design Contract，并按场景仅读取 `roles/designer/catalog/` 中对应的模式卡（PC 中台 `saas-patterns.md` / 手机 H5 `mobile-h5-patterns.md` / `anti-patterns.md` / `token-and-states.md`）。
2. **现状盘点（只读）**：读取目标仓库 `DESIGN.md`、`tokens.json` 与现有共享组件清单；优先复用已有组件与语义 Token，严禁另发明散色或随意新增字号阶梯。
3. **画布出稿与精修（`Stitch MCP`）**：
   - 首次建项目或需对齐规范时走 `design-md` 抽取/对齐 `DESIGN.md`；
   - 新页面/新模块走 `explore-designs` 生成 2–3 个方案供 `owner` 拍板；
   - 定稿后走 `edit-design` 做像素级间距、对比度与层级微调。
4. **工程化设计交付**：写入 `docs/reqs/<id>/03-design.md` 并更新 Issue 产物索引区（`design_canvas` / `design_doc` / `tokens`），必须包含：
   - **《组件映射与 Token 增量表》**：逐元素标明复用哪个现有组件/Token，以及确需新增的语义 Token（若涉及底层共用 Token 变更，必须显式提示补打 `needs:arch`）；
   - **7 态交互清单**：`Default` / `Hover` / `Focus` / `Disabled` / `Loading` / `Empty` / `Error`；
   - **响应式断点与暗黑模式映射**（适用时）。
5. **测试环境视觉走查**：部署测试环境后，用 `Playwright` 对 `test_routes` 执行多断点实拍（如桌面与窄屏关键视口），对比 `design_canvas` 与 `tokens.json`，检查对齐、间距、对比度、溢出与 `Console errors: 0`：
   - 发现问题：按 `- [ ] [UI-N] <页面/区域> — <客观差异与预期>` 输出清单并请求 `stage:changes-requested`；
   - 全部通过（无未勾选 `[UI-N]`）：附实拍截图路径并请求 `GRANT`（`signoff:design` + `deploy_sha`）。

### 2.2 确定性门禁：`roles/designer/check.py`

| 检查项 | 拦截条件（返回退出码 `1`） |
| :--- | :--- |
| 严禁关单 | `signoffAction == "REQUEST_CLOSE"`（设计师永无权关闭 Issue） |
| 出稿必填项 | 出稿阶段产物缺 `design_canvas`、**使用 `pending:`/`TBD`/虚拟占位符**（除非显式标 `SPEC_ONLY`），或 `03-design.md` 缺少《组件映射与 Token 增量表》/ **实质 7 态说明** / **响应式断点** / **暗黑模式映射** 任一节 |
| 散色、渐变与全局 Token 约束 | 标注中直接硬编码裸色值或裸 `linear-gradient(...#...)` 且未映射到 `tokens.json` 语义变量或未注明例外理由；声明 `Global Token Change: YES` 却未显式提示 `needs:arch` |
| 走查实证校验 | 走查阶段请求 `GRANT` 时缺少实拍截图路径、未包含 `Console errors: 0` 实证，或存在未勾选 `[UI-N]` |
| 清单格式校验 | `checklistItems` ID 未匹配 `^UI-[1-9][0-9]*$` |

### 2.3 工具与模型配置要点

- `allowed_mcp`: `["stitch_StitchMCP", "playwright"]`（已移除付费 `mobbin_mobbin`，改由本地按需 `catalog/` 速查卡提供 PC + H5 双栖模式锚定）
- `agy_mode`: `accept-edits`（`sandbox: true`），`model_tier`: `flagship_multimodal`，`effort`: `medium`（复杂首屏定调可升 `high`），`timeout_sec`: `600`（为 Stitch 出图与落盘留足余量），`max_turns_before_restart`: `12`
- `forbidden_actions`: `["close_issue", "edit_business_code", "merge_pr"]`

---

## 三、核心护栏包 2：`roles/qa/`（专职测试 Agent · 唯一终审关单人）

> 定位：测试左移提前锁验收契约，PR 合入测试环境部署后以 `last_green_sha` 守住防退化底线，杜绝假阳性与作弊凑绿。

### 3.1 三阶段闭环 SOP

1. **阶段 A · 开发前测试左移**：读 Issue（PRD + 设计稿 + 契约），在开发开工前输出 `docs/reqs/<id>/04-test-plan.md`：
   - **黑盒验收矩阵**（覆盖正向主链路、边界条件、异常态、权限与空态）；
   - 与开发预先约定 `test_routes` 与关键 `data-testid` 列表并写入 Issue 产物索引区（此阶段**不提前写脆弱 DOM 选择器脚本**）。
2. **阶段 B · 合后测试环境完整回归**：接到部署播报卡后，按 **`last_green_sha..deploy_sha`**（不可变部署版本，禁止使用浮动 `HEAD`）走 **3 通道差异化输入**：
   - 关联 Feature 单 → 读 `01-prd.md` 与 `04-test-plan.md`；
   - 关联 Bug 单 → 读 `bug.yml` 复现步骤与 4 段因果链；
   - 无工单纯重构/依赖改动 → 读 PR Diff，重点跑核心主链路冒烟。
   - 落地/更新可复用 Playwright 脚本至 `tests/e2e/specs/`，在真实测试环境 URL 执行「新功能深测 + 全站核心冒烟 + Console/Network 零报错核验」。
   - 遇失败必走 **3 步 Flaky Triage（假阳性自查）**：① 同条件重跑 1 次排网络/动画抖动；② 对照最新 PRD 与设计稿排查旧用例断言过期（确系过期则 `qa` 自修脚本并留痕）；③ 确认真 Bug 后交叉比对本次 PR Diff 定位疑似源头 PR，回贴 `[QA-N]` 清单。
3. **阶段 C · 隔离测试数据与诚实边界**：
   - 仅使用专用低权限测试账号与预先配置的登录态（如 Playwright `storageState`）；
   - 自建数据统一带 `[QA-RUN-<timestamp>]` 前缀，用例结束在 `finally` / fixture 中自动清理，禁止污染共享基准数据；
   - 遇企业 SSO 弹窗、短信验证码、真实支付或环境不可达时，**强制报 `BLOCKED`** 并说明待人工接力点，严禁跳过或拿本地 Mock 冒充测试环境 `PASS`。

### 3.2 确定性门禁：`roles/qa/check.py`（反作弊铁闸）

| 检查项 | 拦截条件（返回退出码 `1`） |
| :--- | :--- |
| 反作弊 · 禁跳过 | 本次测试脚本 Diff 新增 `.skip(` / `test.fixme(` / `xit(` / `pytest.mark.skip` 等跳过标记 |
| 反作弊 · 禁弱化断言 | 既有断言行被删除或替换为无意义真值断言（如 `expect(true).toBe(true)`），且未附合理过期变更说明 |
| 真实执行实证（独立来源） | `status == "PASS"` 或 `REQUEST_CLOSE` 时，缺失由测试 runner 独立生成的报告产物（如 JUnit/Playwright JSON 报告与退出码元数据）、用例执行数 `> 0`、截图路径或存在 `Console/Network error`；**无法核验独立实证来源直接拒收 `PASS`** |
| 关单前置自检 | `signoffAction == "REQUEST_CLOSE"` 时校验本单无未勾选 `[QA-N]`（随后仍由网关 `core/signoff.py` 二次核验全部前置 `signoff:*` 标签） |
| 清单格式校验 | `checklistItems` ID 未匹配 `^QA-[1-9][0-9]*$` |

### 3.3 工具与模型配置要点

- `allowed_mcp`: `["playwright", "chrome-devtools"]`（按需只读抓包/Console 核验）
- `agy_mode`: `accept-edits`（仅限测试文档与 `tests/e2e/` 写权，`sandbox: true`），`model_tier`: `balanced_long_context`，`effort`: `medium`，`timeout_sec`: `600`，`max_turns_before_restart`: `12`（每次环境回归固定冷启新会话）
- `allowed_write_labels`: `["signoff:qa", "status:ready-for-prod", "stage:changes-requested", "invalid", "duplicate"]`
- `forbidden_actions`: `["edit_business_code", "merge_pr", "override_close"]`
- **双模式权限**：协作者报 Bug 触发的只读复现任务强制走 `--mode plan`（严格只读）；测试环境回归任务走 `accept-edits`（仅限测试文档与 `tests/e2e/` 写权）。

---

## 四、轻量护栏包 3：`roles/architect/`（架构师 · 只读把关）

- **职责与触发**：仅在命中 `needs:arch` 或网关 Diff 预检发现触及骨架（API/数据模型/跨端共用组件/重依赖/鉴权/状态机）时介入。
- **直接复用既有武器**：
  1. 架构与工程底线体检：`arch-harness check --json` + `CONSTRAINTS.md` 核销；
  2. 里程碑与红线审码：调用 `delegate` 异构模型按 `<= 6` 核心文件切片只读终检（配合 `--summary-only` 控制输出体积）；
  3. 仅关注结构、边界、契约与风险，不管像素与文案。
- **`roles/architect/check.py` 门禁**：校验未修改任何业务代码文件、`checklistItems` 匹配 `^ARCH-[1-9][0-9]*$`、禁止 `REQUEST_CLOSE` 与 `merge_pr`。
- **配置要点**：`agy_mode: "plan"`（只读）、`sandbox: true`、`model_tier: "flagship_reasoning"`、`effort: "high"`、`timeout_sec: 300`。

---

## 五、轻量护栏包 4–6：`roles/product/`、`roles/dev-hotfix/` 与 `roles/security/`

### 5.1 `roles/product/`（产品）

- **运行方式**：深度需求共创保留在 AGY 桌面端；本护栏包主要服务桌面端自检与网关快问答。
- **`roles/product/check.py` 门禁**：校验 `01-prd.md` 必含 4 个硬章节（目标、**明确不做**、异常态、Given-When-Then 验收标准），并校验 Issue 产物索引区 YAML 格式合法且无占位符遗留。
- **配置要点**：`agy_mode: "plan"`、`sandbox: true`、`model_tier: "fast_low_cost"`、`effort: "low"`、`timeout_sec: 120`；禁改业务代码、禁关单。

### 5.2 `roles/dev-hotfix/`（热修值班泳道）

- **运行方式**：仅由网关在 TG Bug 楼经权限校验与 **3 秒文件冲突预判无阻断** 后，于干净 `main` Worktree + 随机空闲端口冷启执行，单 Bug 单干净会话，完成后清理 Worktree。
- **`roles/dev-hotfix/check.py` 门禁（与全泳道一致）**：
  1. 校验 PR 正文**必须包含 `Refs #<id>`**，命中 `Closes|Fixes|Resolves #<id>` 立即拦截；该禁自动关单保护**统一覆盖 `dev-feature` 与 `dev-hotfix` 两条泳道**，并由 GitHub 轮询依据 SQLite **`issue_closures` 网关关单授权记录** 兜底重开任何未授权关单（绝不以可编辑标签作豁免）；
  2. 校验已运行对应单测 / `arch-harness check` 且退出码为 `0`；
  3. 禁止 `signoff:*` 写入与 `close_issue`。
- **配置要点**：`agy_mode: "accept-edits"`、`sandbox: true`、`model_tier: "balanced_coding"`、`effort: "medium"`（复杂故障升 `high`）、`timeout_sec: 600`。

### 5.3 `roles/security/`（专项安全审计 · 只读把关）

- **职责与触发**：仅在命中 `needs:security` 时介入，聚焦鉴权、隔离、权限、用户输入、路径/命令执行、密钥与工作流安全边界，严格只读。
- **`roles/security/check.py` 门禁**：
  1. 严禁 `signoffAction == "REQUEST_CLOSE"`；
  2. `checklistItems` ID 必须匹配 `^SEC-[1-9][0-9]*$`，且 `GRANT` 时不得存在未勾选项；
  3. `changed_files` 仅允许只读文档路径（复用 `architect/check.py` 同款严格前缀/后缀/traversal 防护，禁止修改业务代码、`.github/`、`.harness/`、`src/`、`roles/`）；
  4. 严禁 `summary`、`ownerReason`、`checklistItems[].text` 包含明文密钥/Token 或本机绝对路径（`/Users/...`、`/home/...`、TG/GH/API Token、Bearer、PEM 私钥），且报错输出严禁回显命中明文；
  5. `GRANT` 时必须满足 `status == "PASS"`。
- **配置要点**：`agy_mode: "plan"`（只读）、`sandbox: true`、`model_tier: "flagship_reasoning"`、`effort: "high"`、`timeout_sec: 300`、`allowed_write_labels: ["signoff:security", "stage:changes-requested"]`。

---

## 六、新角色 4 步扩展指南（V1 静态注册，V2 热加载）

**V1 减法策略**：启动时按静态注册表加载 `roles/<role_id>/` 并经 `role-hub doctor` 校验（避免引入动态热加载复杂度；`security` 护栏包已按下列 4 步启用，登记 `needs:security` / `signoff:security` 与 `[SEC-N]`）；后续新增 `devops` 等角色时，继续按以下 4 步扩展：

1. **新建声明式目录**：复制 `roles/architect/` 为 `roles/<new_role>/`，填写 `persona.md`、`contract.yaml`、`tools.yaml` 与 `check.py`。
2. **配置发声身份**：默认复用主 Bot + 角色显示名前缀（或按需在 `@BotFather` 创建专属 Bot，Token 仅存环境变量/钥匙串）。
3. **登记字典与路由**：在 [GLOSSARY.md](./GLOSSARY.md) 启用该角色 ID 与对应触发标签（如 `needs:security` / `signoff:security`），在 `projects.yaml` 中绑定该标签及可选 `*_globs` 失效匹配域。
4. **预检上线**：运行 `role-hub doctor`（校验 `contract.yaml` Schema、必填字段、禁用动作与 `check.py` 可执行性），全绿重启守护进程即生效。
