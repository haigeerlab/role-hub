# `role-hub` 阶段 B 实机联调与 Pilot 试验田终验报告

> 所有本机路径与用户名已脱敏占位（`<HOME>` / `<TMPDIR>`），零明文 Token 或密钥。

## 1. 总览矩阵（严格区分 `PASS` / `BLOCKED` / `SKIPPED`）

| 编号 | 验证项 | 状态 | 关键实证摘要 |
| :--- | :--- | :--- | :--- |
| Pilot 仓 | 5 件套最小私有仓 `haigeerlab/role-hub-pilot` | **PASS** | 2 页极简前端 + `DESIGN.md`/`tokens.json` + Playwright 冒烟（`1/1`，`1.1s`，`roles/qa/check.py` 校验 `ok: true`）+ `deploy-staging.yml` + 2 份 Issue 模板；推送 `main@8a07644`，种齐 20/20 标准标签 |
| `G0-3` | TG 可见性、Topics 与 Actions 部署字段 | **PASS** | `can_read_all_group_messages=true`、`is_forum=true`、Topic 双向收发 `message_thread_id=3`；`deploy-staging.yml` Run `50776607698` 返回完整 6 字段（详见 `tasks/gate0-report.md`） |
| `doctor` | `role-hub doctor` 在线一键体检 | **PASS** | `python`、`constraints`、`roles`、`agy_bin`、`gh_bin`、`projects_config`、`telegram`（`file:0600` + Privacy Mode 已关闭）、`gh_auth`（活跃账号校验）、`agy_health` 全部 `PASS`（`ok: true`）；`socket_mode` 在 `bridge.sock` 启动期间实测 `0o600` |
| `/pause`・`/resume` | 全局紧急暂停总开关 | **PASS** | `/pause` 后消息落 `queued_paused` 不派发 AI 任务，`/resume` 恢复正常 |
| `S5` | 桌面端 ↔ TG 实时桥接 + `WAIT_TIMEOUT` | **PASS** | `s5a` 真 `agy -p` 调 `designer` 18.5s 返回 `exit 0` / `PASS` 并同步投递 TG；`s5b` `--timeout 1` 返回 `exit 124` / `ERR_TIMEOUT`（`WAIT_TIMEOUT`），后台任务未取消继续 `PASS`，`inbox --unread-only` 补收 2 条未读；`outbox_flushed: sent=3, dead=0` |
| `S6` | 外部协作者权限边界 + `qa --mode plan` | **PASS** | 越权 `@developer` 与 `/cancel #1` 均被 `ERR_AUTH_DENIED` 硬拦截；`@qa` 路由至 `readonly-repro`（`--mode plan` + `--sandbox`），Pilot 工作区保持干净 |
| `S7` | 双泳道脏文件冲突分流与 Worktree 隔离 | **PASS** | 无交集 `["DESIGN.md"]` 放行并建/收受管 Worktree + 随机端口 `63833`；有交集非 P0 `["src/app.js"]` 报 `ERR_WORKTREE_CONFLICT` 转存备忘录并发送 TG 告警 |
| `S8` | 部署防抖、代次保护、`/status` 与 `<10s` 告警 | **PASS** | 连续 2 次部署（`gen 1 -> 2`），旧 `generation=1` 结论被拒（`stale_generation`）；`/status` 0 Token 正常；模拟 `agy` 离线 `0.01s` 触发 `ERR_AGY_OFFLINE` 并实发 TG 告警 |
| `S9` | 含 `ui-change` + `needs:arch` 真实新功能全闭环 | **PASS** | Issue `#1`、PR `#2`（`Refs #1`，无 `Closes`）、真实 Actions Run `50780332080`（`a9b483f...`）；`architect` 真 `agy -p` 审查通过，全部 `check.py` 门禁 `rc=0`；`signoff:design` 后保持 `OPEN`；`qa` 两步关单后 `CLOSED` + `status:ready-for-prod` 且 `last_green_sha` 推进 |
| `S10` | 多轮打回 `[UI-1]`/`[QA-1]` + 签收失效闭环 | **PASS** | Issue `#3`、缺陷 PR `#4`（`d20518f...`）、修复 PR `#5`（`89f7090...`）；未勾选项硬阻断 `qa_close`；UI 变动触发 `sync_signoff_invalidation`（`designer` 置 `STALE` 并移除 GitHub `signoff:design` 标签）；修复复测通过后 `CLOSED` + `status:ready-for-prod` |
| `S11` | 未授权关单重开 + P0 特批 + `/cancel` 三校验 | **PASS** | Issue `#6` 手工关单自动重开（`OPEN`）；无 `priority:p0` 的 `/override-close` 被拒，补标后 `#6` 关单（`override:closed`）并自动建出遗留单 `#7`（`type:followup`）；symlink 逃逸被拒；Issue `#8` 执行 `/cancel` 安全回收 Worktree 并关单（`cancelled`） |

## 2. 阶段 B 实机捕获并修复的缺陷

1. **macOS Python.org framework 缺失 CA bundle**：`urllib` 请求 TG Bot API 报 `CERTIFICATE_VERIFY_FAILED`；已在 `src/role_hub/adapters/telegram.py` 增加严格 TLS 校验下的系统 `/etc/ssl/cert.pem` 回退。
2. **多 GitHub 账号场景 `gh auth status` 误判**：本机存在非活跃过期账号导致默认 `gh auth status` 返回 `rc=1`；已在 `src/role_hub/adapters/github.py:check_auth` 切换为 `gh auth status --active --hostname github.com`。
3. **阶段 B 真实接线补齐**：补齐 `cli/doctor.py` 在线体检（支持 `0600` `tg.token` 与 `projects.yaml`）、`adapters/store.py:list_active_worktrees`、`orchestrator/dispatcher.py`（`/deployed`、`/override-close`、`/cancel` 三校验清 worktree、`sync_signoff_invalidation`、按角色透传 `check.py` 参数、`checklist_items` 持久化及 TG 镜像投递）与 `cli/daemon.py` 轮询主循环。

## 3. 执行边界说明（诚实留痕）

- `S6` 中模拟协作者 ID（`999000002`）仅在测试进程内存配置中注入，未污染本机 `~/.role-hub/projects.yaml`。
- `S9` 中 `01-prd.md`、`02-adr.md`、`03-design.md`、`04-test-plan.md` 使用结构化最小产物夹具写入分支，并经真实 `agy -p`（`architect`）审查与 `product`/`designer`/`qa` 全部 `check.py` 门禁实校验。
- 所有 `S9`–`S11` 涉及的 Issue、PR、Merge、GitHub Actions 部署与 Playwright 冒烟均为真实远端/本机执行，未 Mock 伪绿。
