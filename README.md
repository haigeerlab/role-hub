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
