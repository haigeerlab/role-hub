# `role-hub` 阶段 A 执行清单

- [x] M0.1 `bootstrap`：建仓、迁入 9 份定稿文档、初始化 `arch-harness` 与 `autopilot`、配置 `pre-commit` 与 `.venv`（commit `7d247e9`）
- [x] M0.2 `gate0-probes`：实跑 `G0-1`（`agy -p` 无头/沙箱/隔离/超时/`agy usage`）与 `G0-2`（桌面端 `wait` 唤醒与取消），`G0-3` 标注 `PENDING`（详见 `tasks/gate0-report.md`）
- [x] M1 `core-kernel` + `sqlite-store` + 离线剧本 `S1`–`S4`（`core/` 分支覆盖 99%，29/29 全绿）
- [x] M2 `runtime-adapters` + `orchestrator-daemon` + 安全负向 `AB-01`–`05`、`AB-07`–`09`（47/47 全绿，`doctor --offline` 通过）
- [x] M3.1 `role-harnesses`（5 角色 4 件套 + L4 正反夹具 + `AB-06`）+ 阶段 A 全检与红线终检（54/54 全绿，7/7 门禁 `PASS`，槽位 3 终检 `APPROVE`）
- [x] 阶段 B（真机联调）：Pilot 5 件套私有仓建仓推送 + `G0-3` + `doctor` + `S5`–`S11` 实机大考全绿（详见 `tasks/gate0-report.md`、`tasks/stage-b-report.md`）
