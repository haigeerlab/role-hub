# `role-hub` 能力地图与里程碑双层验证（CAPABILITY-MAP v1.1 定稿）

> **交叉索引**：[PRD.md](./PRD.md) · [GLOSSARY.md](./GLOSSARY.md) · [FLOWS-AND-STATES.md](./FLOWS-AND-STATES.md) · [CONTRACTS.md](./CONTRACTS.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [ROLE-HARNESS-SPEC.md](./ROLE-HARNESS-SPEC.md) · [TESTING-STRATEGY.md](./TESTING-STRATEGY.md) · [CONSTRAINTS.md](./CONSTRAINTS.md)

## 一、模块依赖与里程碑总表

| Module id | Responsibility | Depends on | Milestone | Status |
| --- | --- | --- | --- | --- |
| bootstrap | 新建 `haigeerlab/role-hub` 仓，迁入 7 份 v1.2 定稿文档与 `CONSTRAINTS.md`；执行 `arch-harness init`（经纬 SLGH + `ext-python`）与 `git config core.hooksPath .githooks`<br>验收：`arch-harness check --json` 通过；`pre-commit` 正反拦截生效 | — | M0 | done |
| gate0-probes | 跑通 `G0-1`（`agy` 无头调用/订阅计费/沙箱拒访 `~/.role-hub/`/空 `GH_CONFIG_DIR`）、`G0-2`（桌面端 `wait` 唤醒与取消）、`G0-3`（TG Bot 可见性与 Actions `deploy_workflow` 字段）<br>验收：三项实证输出留痕并固化实际命令参数 | bootstrap | M0 | done |
| core-kernel | L1 `src/role_hub/core/` 全部纯函数（`models` / `state_machine` / `signoff` / `routing` / `circuit` / `parsers`）<br>验收：`coverage --source=src/role_hub/core --fail-under=95` 全绿且 0 I/O | bootstrap | M1 | done |
| sqlite-store | `adapters/store.py` 10 表 SQLite WAL、单线程 `ThreadPoolExecutor(max_workers=1)`、幂等崩溃恢复、`signoffs` 与 `issue_closures`、`outbox_events`<br>验收：并发幂等/同键异载荷/崩溃重入/部分唯一索引测试全绿 | core-kernel | M1 | done |
| runtime-adapters | `telegram`（单 Bot 轮询+游标）、`github`（`gh` 只读/受控写入）、`git_worktree`（三校验+`sandbox_root` 归属标记）、`agy_runner`（指纹回收+隔离）、`ipc_server`（Unix Socket `0600` + `peercred` + per-client 令牌）、`memos`<br>验收：L2 适配测试与 `AB-02`–`AB-05`、`AB-08`、`AB-09` 全绿 | sqlite-store, gate0-probes | M2 | done |
| orchestrator-daemon | `orchestrator/{dispatcher,regression,scheduler}`（5 道闸、60s 防抖、批次继承 `last_green_sha`、Outbox 二次验签、10s/60s 告警）+ `cli/{daemon,bridge,mcp_server,doctor}` + `/pause`·`/resume` + `launchd` plist<br>验收：L3 并发仿真与 `AB-01`、`AB-07` 全绿；`role-hub doctor` 通过 | runtime-adapters | M2 | done |
| role-harnesses | 静态 5 角色包 `roles/{product,designer,architect,dev-hotfix,qa}/`（`persona.md` + `contract.yaml` + `tools.yaml` + `check.py`）与正反双链路夹具<br>验收：L4 全部 `check.py` 正反夹具与 `AB-06` 全绿 | orchestrator-daemon | M3 | done |
| pilot-e2e | 独立轻量 Pilot 仓（2 页 UI + `DESIGN.md` + `tokens.json` + Playwright）实机 L5 全链路冒烟<br>验收：跑通 `S9`–`S11` 与 PRD 6.3 全部 6 条验收标准，零事故后准入 `live-saas-fe` | role-harnesses | M3 | done |

## 二、单向构建顺序

Build order: bootstrap → gate0-probes → core-kernel → sqlite-store → runtime-adapters → orchestrator-daemon → role-harnesses → pilot-e2e

```text
M0: bootstrap ──► gate0-probes
        │
        ▼
M1: core-kernel ──► sqlite-store
                          │
                          ▼
M2: runtime-adapters ──► orchestrator-daemon
                                │
                                ▼
M3: role-harnesses ──► pilot-e2e
```

## 三、里程碑双层过关门禁总表（功能验证 + 场景验证 `S1`–`S11`）

> **硬纪律**：每个里程碑必须同时通过 **功能验证（组件/门禁对不对）** 与 **场景验证（端到端流程通不通）**，未全绿严禁进入下一里程碑，绝不把验证全攒到最后。所有实机场景须如实标注 `PASS` 或 `BLOCKED` 并留存实证。

| 里程碑 | 功能验证（Functional） | 场景验证（Scenario `S1`–`S11`） |
| :--- | :--- | :--- |
| **M0**<br/>Day-0 骨架与实证 | 1) `arch-harness check --json` 全绿；<br/>2) `.githooks/pre-commit` 正反实测（故意写入压制注释或疑似密钥被拦截，正常提交放行） | 逐项实跑并留痕 [TESTING-STRATEGY.md](./TESTING-STRATEGY.md) **`G0-1` / `G0-2` / `G0-3`**（`agy` 无头调用与沙箱拒访、桌面端 `wait` 唤醒与取消、TG 单 Bot 可见性与 Actions `deploy_workflow` 字段） |
| **M1**<br/>纯核 + SQLite 底座 | 1) `coverage run --branch --source=src/role_hub/core --fail-under=95` 全绿；<br/>2) `core/` 零 I/O 边界检查通过；<br/>3) 10 表 WAL + 单线程 executor + 部分唯一索引单测全绿 | **离线全链路确定性剧本回放（0 Token）**：<br/>• **`S1` 常规新功能全流程状态转移**：建单 → `stage:prep` → `in-dev` → `signoff:arch` → `in-staging` → `signoff:design` → `qa` 两步关单写 `issue_closures` → 整批全 PASS 推进 `last_green_sha`；<br/>• **`S2` 签收失效与关单硬拦截**：`signoff:design` 后改 UI 文件自动撤销签收 → `qa` 关单报 `ERR_SIGNOFF_MISSING`；<br/>• **`S3` 熔断与防腐重启**：连续 2 轮阻断触发 `ERR_CIRCUIT_OPEN`、复核 `PASS` 归零、第 12 轮触发落盘重启换新会话 ID；<br/>• **`S4` 崩溃重启恢复**：`IN_PROGRESS` 宕机重启 → 三项指纹匹配回收（PID 复用不误杀）+ 复位 `FAILED_RETRYABLE` 重入 |
| **M2**<br/>外设适配 + 守护进程 + 桌面端桥接（首次真机联通） | 1) `role-hub doctor` 一键体检全绿（TG 连通/Privacy Mode、`gh auth`、`agy server`、Socket 权限、`roles/` 静态校验）；<br/>2) `/pause` 与 `/resume` 全局暂停总开关实测；<br/>3) 安全负向用例 `AB-01..AB-05`、`AB-07..AB-09` 全绿 | **真 TG + 真 GitHub + 真桌面端联通演练**：<br/>• **`S5` 桌面端 ↔ TG 零复制实时快问答**：`sync_wait` 收到 `designer` 回复即唤醒原桌面端会话 + `WAIT_TIMEOUT` 不取消后台；<br/>• **`S6` 外部协作者权限边界**：`collaborator` 报 Bug 触发 `qa --mode plan` 只读复现建单停待 `/approve`；越权改码/关单被 `ERR_AUTH_DENIED` 硬拦；<br/>• **`S7` 双泳道并发与冲突分流**：`dev-feature` 持脏文件时 `dev-hotfix` 无交集独立 Worktree 成功、有交集非 P0 落 `~/.agent-memos/<project>.md`；<br/>• **`S8` 部署防抖与异常观测**：连发 2 次 `/deployed` 触发 60s 合并与旧 `generation` 拒提交 + 零 Token 播报卡 + `/status` + 模拟 `agy` 离线 `< 10s` 告警 |
| **M3**<br/>角色护栏包 + Pilot 试验田终验（准入生产仓大考） | 1) 5 角色 `roles/*/check.py` 正反双链路夹具全绿；<br/>2) `AB-06` 全绿（禁 `Closes #ID`、设计师禁关单、`qa` 禁 `.skip`/弱化断言/缺独立测试报告拒收 `PASS`） | **独立轻量 Pilot 仓端到端实机大考**：<br/>• **`S9` 含 `ui-change` + `needs:arch` 真实新功能全闭环**：建单 → 设计出稿 → 架构契约 → 提前用例 → 开发提 PR（`Refs #ID`）→ 架构签收 → 部署零 Token 播报 → 设计签收 → 测试回归关单打 `status:ready-for-prod` 并推进 `last_green_sha`；<br/>• **`S10` 多轮打回与签收失效真实闭环**：刻意注入 1 个 UI 间距问题 + 1 个功能 Bug → `[UI-1]`/`[QA-1]` 打回修复 → 验证改 UI 撤销 `signoff:design` 重审 → 全部 `[x]` 关单；<br/>• **`S11` 异常与安全兜底真实闭环**：手工误关 Issue 按 SQLite `issue_closures` 自动重开 + `priority:p0` `/override-close` 自动生 `type:followup` 单 + `/cancel` 三校验安全回收 Worktree |

> **准入生产仓门槛**：仅当 M3 全部 `S9`–`S11` 实机通过且留痕，`role-hub` 方可接入真实生产仓库 `live-saas-fe`。

## 四、Pilot 试验田仓最小规格（5 件套，半天内建好）

为了低成本跑通 M3 实机大考，Pilot 仓只保留以下 5 样最小资产：

1. **2 页极简前端页面**（如列表页 + 导出弹窗页，带清晰路由与 `data-testid` 锚点）。
2. **`DESIGN.md` + `tokens.json`**（供 `designer` 验证 Token 复用、增量表与视觉走查）。
3. **1 套 Playwright 冒烟脚本**（验证 `qa` 独立 JSON/JUnit 报告产物来源核验与反作弊门禁）。
4. **1 个极简 `deploy-staging.yml` Workflow**（验证 `G0-3` 字段与部署完成轮询触发）。
5. **2 个标准 Issue 模板**（`.github/ISSUE_TEMPLATE/feature.yml` 与 `bug.yml`，含产物索引区定界块）。

## 五、实战运维补充清单

- **`/pause` 与 `/resume` 全局紧急暂停总开关**：`owner` 专用、0 Token，遇到异常疯狂触发或配额紧张时立刻止血（冻结新任务派发、不丢入队消息、保留 `/status` 探活）。
- **`role-hub doctor` 一键体检**：启动与切换项目前自动核验 TG 连通性与 Privacy Mode、`gh auth`、`agy server`、Unix Socket 权限、`roles/` 静态校验及 `CONSTRAINTS.md` 状态，减少盲排障。
- **诚实留痕纪律**：所有 `G0-*` 与 `S1`–`S11` 验收结论严格区分 `PASS` / `BLOCKED` / `SKIPPED`，严禁拿 Mock 或跳过冒充实机通过。

## 六、M0 建仓初始化命令参考（待挂载目标仓后执行）

```bash
arch-harness init \
  --repo ~/Documents/haigeerlab/role-hub \
  --shape single \
  --blueprint contract-core \
  --languages py \
  --capability python-cli \
  --rule-key role-hub \
  --gate "lint=ruff check src tests" \
  --gate "test=python3 -m unittest discover -s tests -t . -v" \
  --with-docs \
  --json
git -C ~/Documents/haigeerlab/role-hub config core.hooksPath .githooks
```
