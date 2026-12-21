# `security` 角色扩展模块规格（V2-SEC）

> 遵循 [ROLE-HARNESS-SPEC.md](../docs/ROLE-HARNESS-SPEC.md) 第六节 4 步扩展指南，在保持既有 5 角色与零破坏边界的前提下新增只读专项安全审计角色 `security`。

## 一、目标与明确非目标

- **目标**：完成 `security` 角色的 L1 纯判定核、声明式 4 件套护栏包（`roles/security/`）与 L3/L4 运行时接线，使 `needs:security` 工单具备签收门禁（`signoff:security`）、基于 `security_globs` 的签收失效保护、`SEC-N` 清单拦截、协作者权限隔离与零明文密钥泄露校验。
- **明确非目标**：
  - 不实现角色动态热加载（继续沿用静态注册表）；
  - 不修改 `CONSTRAINTS.md`、`.harness/manifest.json`、`.github/*` 或任何既有 `haigeerlab` 插件；
  - 不在本公开仓写入本机绝对路径、用户名或真实 Token/密钥；
  - 不发起真实 Telegram / GitHub 远端网络调用。

## 二、模块切片与构建顺序

### `M1-security-core`（L1 纯判定核，零 I/O）

- `src/role_hub/core/models.py`：
  - 新增 `RoleId.SECURITY = "security"`，加入 `HEADLESS_ROLES`；
  - `ROLE_DISPLAY_NAMES["security"] = "安全审计"`；
  - `ROLE_SIGNOFF_LABELS["security"] = "signoff:security"`；
  - `ROLE_CHECKLIST_PREFIXES["security"] = "SEC"`；
  - 更新 `ROLE_RESULT_JSON_SCHEMA` 的 `checklistItems[].id` 正则为 `^(UI|QA|ARCH|PM|SEC)-[1-9][0-9]*$`。
- `src/role_hub/core/parsers.py`：
  - 更新 `CHECKLIST_LINE_RE`、`CHECKLIST_ID_RE` 加入 `SEC`；
  - 更新 `SIGNOFF_MARKER_RE` 加入 `security`。
- `src/role_hub/core/routing.py`：
  - `MENTION_ALIASES` 新增 `"@security"`、`"@安全"`、`"@安全审计"` → `(RoleId.SECURITY.value, None)`；
  - `COLLABORATOR` 提及 `RoleId.SECURITY.value` 时严格返回 `auth_denied` / `ERR_AUTH_DENIED`（AB-01）。
- `src/role_hub/core/signoff.py`：
  - `evaluate_signoff_invalidation` 增加可选参数 `security_globs: tuple[str, ...] | list[str] = ()`（向后兼容默认 `()`）；当 `changed_files` 命中 `security_globs` 时将活跃 `security` 签收置为失效列表；
  - `check_qa_close_guard` 当 `"needs:security" in labels` 时，校验可信 `signoff:security`（`PASS`、匹配 `deploy_sha` 与 `current_generation`）且无未勾选 `SEC-` 项。
- `src/role_hub/core/state_machine.py`：
  - 新增 `security_signoff` 事件：`actor == "security"`、`needs:security` 在标签中、工单 `is_open` 且阶段为 `stage:in-dev` 或 `stage:in-staging`（在 `stage:in-staging` 时额外校验 `task_generation == issue.generation`）、无未勾选 `SEC-` 项 → 放行并添加 `signoff:security`、`grant_signoff_role="security"`、`close_issue=False`；
  - `request_changes` 允许 `security` 参与（仅当 `"needs:security" in issue.labels`），打回时撤销 `security` 签收并移除 `signoff:security` 标签；
  - `override_close` 的 `followup_labels` 继承列表中加入 `"needs:security"`。
- 同步补充 `tests/unit/` 单测，确保 `core/` AST 零 I/O 纯净且分支覆盖率 `>= 95%`。

### `M2-security-harness`（角色护栏包 4 件套 + 文档同步）

> 置于 `M3-security-runtime` 之前，确保每个模块合入后 `role-hub doctor --offline --json` 均保持全绿。

- 新增 `roles/security/` 四件套（参考 `roles/architect/` 极薄风格）：
  - `persona.md`：只读专项安全审计角色 SOP、红线与 `SEC-N` 清单规范；
  - `contract.yaml`：`schemaVersion: 1`、`role_id: "security"`、`required_labels_any: ["needs:security"]`、`allowed_write_labels: ["signoff:security", "stage:changes-requested"]`、`forbidden_actions: ["close_issue", "edit_business_code", "merge_pr"]`、`checklist_prefix: "SEC"`、`pre_submit_check: "roles/security/check.py"`；
  - `tools.yaml`：`schemaVersion: 1`、`role_id: "security"`、`agy_mode: "plan"`、`sandbox: true`、`allowed_mcp: []`、`allowed_cli: ["gh", "git", "arch-harness", "kb", "delegate"]`；
  - `check.py`（纯标准库，CLI 支持 `--result` / `--workspace` / `--changed-files`），强制 5 项确定性校验：
    1. 严禁 `signoffAction == "REQUEST_CLOSE"`；
    2. `checklistItems` ID 必须匹配 `^SEC-[1-9][0-9]*$`，且 `GRANT` 时不得存在未勾选项；
    3. `changed_files` 仅允许只读文档路径（复用 `architect/check.py` 同款严格前缀/后缀/traversal 防护，禁止修改业务代码、`.github/`、`.harness/`、`src/`、`roles/`）；
    4. 严禁 `summary`、`ownerReason`、`checklistItems[].text` 包含明文密钥/Token 或本机绝对路径（`/Users/...`、`/home/...`、TG/GH/API Token、Bearer、PEM 私钥），**且错误输出严禁回显命中密钥明文**；
    5. `GRANT` 时必须满足 `status == "PASS"`。
- 在 `tests/roles/test_role_checks.py` 增加 `security` 正反双链路测试（含密钥泄露拦截且错误输出不含明文）。
- 同步更新 `docs/GLOSSARY.md` 与 `docs/ROLE-HARNESS-SPEC.md` 登记 `security`、`needs:security`、`signoff:security` 与 `SEC-N`。

### `M3-security-runtime`（L3/L4 网关与入口接线）

- `src/role_hub/cli/doctor.py`：`STATIC_ROLES` 加入 `"security"`。
- `src/role_hub/cli/mcp_server.py`：`VALID_ROLES` 加入 `"security"`。
- `src/role_hub/orchestrator/dispatcher.py`：
  - `ProjectConfig` 与 `load_projects_config` 增加 `security_globs`（默认值 `("CONSTRAINTS.md", "**/*auth*", "**/*auth*/**", "**/*security*", "**/*security*/**", "**/*secret*", "**/*secret*/**", ".github/workflows/**")`）；
  - `sync_signoff_invalidation` 透传 `security_globs=proj.security_globs`；
  - `/override-close` followup 继承列表加入 `"needs:security"`；
  - `check.py` 调用分支中为 `RoleId.SECURITY.value` 透传 `--changed-files`（与 `architect` 对齐）；
  - 签收持久化白名单从硬编码 3 角色改为 `role_id in ROLE_SIGNOFF_LABELS`（覆盖 `security`）。
- `src/role_hub/orchestrator/regression.py`：`format_deploy_card` 当 `"needs:security" in labels` 时自动包含 `@security`。
- `src/role_hub/orchestrator/scheduler.py`：`format_daily_patrol_card` 新增可选参数 `security_pending: list[int] | None = None`，`tick_daily_patrol` 汇总 `stage:in-staging` 且命中 `needs:security` 但缺 `signoff:security` 的工单。
- `templates/projects.example.yaml`：补充 `security_globs` 示例字段。
- 补充 `tests/orchestrator/` 与 `tests/security/` 覆盖上述接线、权限拦截与端到端签收失效/持久化。

## 三、验收标准（S1–S9）

- **S1**：`RoleId.SECURITY` 已纳入 `HEADLESS_ROLES`、`ROLE_SIGNOFF_LABELS`、`ROLE_CHECKLIST_PREFIXES` 与 JSON Schema，`core/` AST 零 I/O 测试全绿。
- **S2**：`SEC-1` 等合法清单与 `security` 签收标记可正常解析；非法 ID（如 `SEC-0`）被拒绝。
- **S3**：`owner` 可 `@security` / `@安全` / `@安全审计` 路由到 `security`；`collaborator` 提及均返回 `ERR_AUTH_DENIED`。
- **S4**：`needs:security` 工单缺有效 `signoff:security` 或存在未勾选 `SEC-N` 时，`qa_close` 返回 `ERR_SIGNOFF_MISSING`；命中 `security_globs` 变更后 `security` 签收自动置 `STALE`。
- **S5**：`security_signoff` 与 `request_changes`（需 `needs:security`）状态转移正确，`override_close` 继承 `needs:security` 到遗留单。
- **S6**：`roles/security/check.py` 正向通过，反向准确拦截 `REQUEST_CLOSE`、非法 `SEC-` ID、未勾选项 `GRANT`、非 `PASS` `GRANT`、越界修改业务代码、以及明文密钥/本机路径且报错不泄露明文。
- **S7**：`role-hub doctor --offline --json` 校验 6 角色全绿；`mcp_server` 接受 `to: "security"`。
- **S8**：`dispatcher` 正确向 `roles/security/check.py` 传递 `--changed-files`、持久化 `signoff:security`、按 `security_globs` 失效并撤销标签；`format_deploy_card` 与 `tick_daily_patrol` 正确体现 `needs:security`。
- **S9**：`ruff check src tests`、全量 `unittest`、`core/` 分支覆盖 `>= 95%`、`arch-harness check` 全绿，且未触碰 `CONSTRAINTS.md`、`.harness/manifest.json`、`.github/*`。
