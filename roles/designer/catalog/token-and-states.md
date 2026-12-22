# Semantic Tokens, 7 States & Accessibility Quick Card

Distilled from `ui-ux-pro-max-skill` (`52f80ca`, `quick-reference.md` + `pro-rules.md`) and `BMAD-METHOD` (`466d382`, `rubric-ux.md`).

---

## 1. Semantic Token Discipline
- Reference tokens strictly via CSS custom properties declared in target `tokens.json` (e.g., `var(--color-surface-panel)`).
- Never copy full token tables into feature specs; document **deltas only**.
- If a change requires editing a shared/global token, mark `Global Token Change: YES` and include `needs:arch`.
- In Light/Dark AA contrast tables, always reference semantic `var(--color-*)` variables rather than bare hex literals so `check.py` raw-color gates stay green.
- Exception rule: if an external brand logo or chart series requires a literal hex value, annotate the same line with `exception` / `例外` + justification.

## 2. Substantive 7-State Checklist
Every surface in `03-design.md` must specify both visual token change and functional rule:
1. **`Default`**: Base resting tokens, clear reading order, primary CTA visible.
2. **`Hover`**: Subtle surface/border shift (never hover-only access to critical actions; no layout-shifting transform).
3. **`Focus`**: Visible `:focus-visible` ring (`2px solid var(--color-border-focus)`, `2px` offset); never obscured by sticky headers or overlays (`focus-not-obscured`).
4. **`Disabled`**: Reduced visual emphasis + native `disabled` semantics + explicit reason (tooltip or adjacent note) distinguishing `disabled` from `read-only`.
5. **`Loading`**: Geometry-preserving `Skeleton` for `> 1s` initial loads; button spinner + disabled duplicate-click guard for async submits; keep existing rows visible during refresh.
6. **`Empty`**: Actionable next step; distinguish `first-run` vs `filtered-empty`.
7. **`Error`**: Plain cause + concrete recovery path (retry / edit / reset), attached near field (`aria-describedby`) or inline `AlertBanner` while preserving user input.

## 3. WCAG 2.2 AA & Dark Mode Checks
- Normal text contrast: `>= 4.5:1` independently in **both** Light and Dark themes.
- Large text, meaningful icons, borders, and focus indicators: `>= 3.0:1`.
- Web pointer targets: desktop `>= 24×24 CSS px`; **mobile/H5 touch targets `>= 44×44 CSS px` (`>= 8px` gap)**.
- `prefers-reduced-motion: reduce`: disable or simplify non-essential transitions without breaking final state.
- Status badges/counts updated dynamically should avoid stealing focus (use `aria-live="polite"` carefully where warranted).

## 4. Layout, Wrapping & CJK/IME Hygiene
- **Long tokens (IDs, SHAs, URLs)**: Apply `overflow-wrap: anywhere` inside shrinkable flex/grid children (`min-width: 0`); never apply `word-break: break-all` to normal prose.
- **Chip/Tag collections**: Wrap before shrinking labels; overflow `+n` disclosures must be keyboard-operable.
- **Fixed bars & scroll**: Reserve safe padding so sticky headers/footers never hide scroll content or focused fields; keep `min-h-dvh` on mobile shells.
- **Tables**: Always wrap wide tables in an internal `overflow-x: auto` container; if using `table-layout: fixed`, define explicit column widths (`<colgroup>`).
- **IME safety (CJK)**: Any custom `Enter` submit shortcut must guard `event.isComposing` / `keyCode === 229` and always keep an explicit submit button.
