# CONSTRAINTS.md — `role-hub` 仓库自治红线

> A 档受保护文件：未经人工拍板禁止删改或放宽。预算：`<= 40` 行、`<= 15` 条。

## 硬红线（MUST NOT）

- C01 `src/role_hub/core/` MUST NOT 导入 `adapters`/`orchestrator`/`cli`/`subprocess`/`socket`/`urllib`/`sqlite3`/`os`/`shutil` 或执行任何磁盘/网络 I/O 与 `Path.resolve()`。
- C02 所有角色关单、签收与标签写入 MUST NOT 由 LLM 直连执行，必须经 `check.py` 与网关代码闸门代执行，关单兜底唯一信任 SQLite `issue_closures` 授权记录。
- C03 角色子进程 MUST NOT 获得 `bridge.sock` per-client 令牌或可写 `gh` 凭据（强制空 `GH_CONFIG_DIR` + 只读 token + 沙箱拒访 `~/.role-hub/`）。
- C04 删除或覆盖 Worktree 与 `sandbox_root` 下临时目录前，MUST NOT 跳过三校验（allowlist 根目录内、至少下一级、已验证 Git 或 `task_id` 归属标记）。
- C05 守护进程重启回收残留 `pgid` 时，MUST NOT 仅凭 `pgid` 发 `killpg`；必须比对 `(pgid, proc_start_time, cmd_fingerprint)` 三项全一致。
- C06 子进程与数据库操作 MUST NOT 使用 `shell=True` 或拼接 SQL 字符串，一律 `argv` 列表与 `?` 参数化占位符。
- C07 `deploy_sha` 回归、签收与基线推进 MUST NOT 使用浮动 `HEAD`；`last_green_sha` 仅在最新 `generation` 整批全绿（继承未失效结论）后推进。
- C08 日志、报错、PR 与公开仓 MUST NOT 出现本机绝对路径、用户名或明文 Bot Token/密钥。
- C09 本项目 MUST NOT 修改既有 `haigeerlab` 插件（`autopilot` / `spec-guard` / `arch-harness` / `delegate` / `kb` / `agent-relay`）。

## 权衡线（PREFER）

- C10 运行态 PREFER `Python >= 3.10` 标准库，仅允许 `PyYAML` 与 JSON Schema 校验器两项极简必需包，禁止引入 Redis/Postgres/LangGraph 等重型中间件。
- C11 `store.py` PREFER 单线程专用 `ThreadPoolExecutor(max_workers=1)` 串行化全部 SQLite 写事务，严禁跨线程共享连接。
- C12 V1 PREFER 单 TG Bot + 角色显示名前缀、仅 Unix Domain Socket 桥接与启动静态 5 角色注册表，避免过早抽象增加测试面。
