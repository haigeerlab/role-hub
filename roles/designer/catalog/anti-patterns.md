# Anti-Patterns & AI-Template-Slop Replacements

Distilled from `ui-ux-pro-max-skill` (`52f80ca`) and `agency-agents` `design-ui-finish-gate-reviewer.md` (`dca2ec4`).

| # | AI-Slop Anti-Pattern | Why It Fails | Concrete Replacement |
|---|---|---|---|
| 1 | **Purple/pink/blue neon chrome gradients** | Signals generic AI template; distracts from operational signal and breaks token discipline | Use flat semantic surfaces (`surface-canvas`, `surface-panel`) and single brand accent |
| 2 | **Card-inside-card nesting** | Wastes horizontal space, creates noisy box soup, obscures hierarchy | Use hairline dividers (`border-subtle`), spacing rhythm (`4px`/`8px`), and subtle row hover tints |
| 3 | **Four oversized equal-weight KPI cards** | Treats every metric identically and pushes primary work table below the fold | Use compact horizontal `KpiStrip` with clickable cross-filters and `tabular-nums` |
| 4 | **Glassmorphism / heavy blur in ops tools** | Hurts contrast, legibility, and rendering cost on dense data views | Reserve backdrop scrim strictly for `<dialog>` / `Drawer` focus isolation |
| 5 | **Emoji as structural UI icons** | Renders inconsistently across OS fonts and cannot adopt semantic tokens | Use single-family SVG vector icons with matching stroke width and `aria-hidden="true"` beside text |
| 6 | **Color-only status badges or steppers** | Fails color-blind and dark-mode scannability | Pair semantic fg/bg token with icon/dot + explicit status label |
| 7 | **Placeholder text replacing `<label>`** | Disappears on input, breaks accessibility and complex form review | Persistent visible `<label>`, optional helper text, inline error below field |
| 8 | **Single generic empty state** | Leaves filtered users thinking their data vanished | Split `first-run` (create CTA) vs `filtered-empty` (active filter count + clear button) |
| 9 | **Vague audit prose ("clean / modern / premium")** | Cannot be verified or implemented deterministically | Name exact element, token/layout defect, user impact, and target verification viewport |
| 10 | **Blind light-to-dark inversion** | Crushes divider contrast, causes halation, drops muted text below 4.5:1 | Map independent dark semantic tokens and verify contrast separately in both themes |
