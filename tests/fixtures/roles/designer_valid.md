# 导出弹窗设计交付

- `design_canvas`: https://stitch.google.com/projects/128

## 组件映射与 Token 增量表
| 元素 | 复用组件/Token | 说明 |
| --- | --- | --- |
| 背景 | `var(--color-surface)` | 复用现有 Token |

## 7 态交互清单
| 状态 | 视觉与行为 |
| --- | --- |
| Default | 使用 `var(--color-surface)` 默认态 |
| Hover | 背景微亮 `var(--color-surface-hover)` |
| Focus | 显示 `2px solid var(--color-border-focus)` 焦点环 |
| Disabled | 降权并附禁用原因说明 |
| Loading | 显示几何稳定骨架屏与提交 spinner |
| Empty | 区分首次空态与筛选无结果态 |
| Error | 保留用户输入并提供重试入口 |

## 响应式断点
- Desktop (`>= 1280px`) 居中弹窗；Mobile (`< 768px`) 全高底部面板（`44px` 触控热区）。

## 暗黑模式映射
- Dark Theme 下使用 `var(--color-surface)` 与 `var(--color-border-subtle)` 独立校验 AA 对比度。
