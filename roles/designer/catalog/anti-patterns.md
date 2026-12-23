# Anti-Patterns & AI-Template-Slop Replacements

Distilled from `ui-ux-pro-max-skill` (`52f80ca`), `agency-agents` `design-ui-finish-gate-reviewer.md` (`dca2ec4`), and M6–M9 production audits.

| # | AI-Slop Anti-Pattern | Why It Fails | Concrete Replacement |
|---|---|---|---|
| 1 | **Unmotivated neon chrome gradients in ops consoles** | Signals generic AI template on dense tools, hurts legibility and breaks token discipline | Use flat semantic surfaces (`surface-canvas`, `surface-panel`) and single brand accent in ops tools; allow token-governed aurora gradients only on expressive brand/landing surfaces anchored in `DESIGN.md` |
| 2 | **Card-inside-card nesting** | Wastes horizontal space, creates noisy box soup, obscures hierarchy | Use hairline dividers (`border-subtle`), spacing rhythm (`4px`/`8px`), and subtle row hover tints |
| 3 | **Four oversized equal-weight KPI cards** | Treats every metric identically and pushes primary work table below the fold | Use compact horizontal `KpiStrip` with clickable cross-filters and `tabular-nums` |
| 4 | **Glassmorphism / heavy blur in ops tools** | Hurts contrast, legibility, and rendering cost on dense data views | Reserve backdrop scrim strictly for `<dialog>` / `Drawer` focus isolation |
| 5 | **Emoji as structural UI icons** | Renders inconsistently across OS fonts and cannot adopt semantic tokens | Use single-family SVG vector icons with matching stroke width and `aria-hidden="true"` beside text |
| 6 | **Color-only status badges or steppers** | Fails color-blind and dark-mode scannability | Pair semantic fg/bg token with icon/dot + explicit status label |
| 7 | **Placeholder text replacing `<label>`** | Disappears on input, breaks accessibility and complex form review | Persistent visible `<label>`, optional helper text, inline error below field |
| 8 | **Single generic empty state** | Leaves filtered users thinking their data vanished | Split `first-run` (create CTA) vs `filtered-empty` (active filter count + clear button) |
| 9 | **Vague audit prose ("clean / modern / premium")** | Cannot be verified or implemented deterministically | Name exact element, token/layout defect, user impact, and target verification viewport |
| 10 | **Blind light-to-dark inversion** | Crushes divider contrast, causes halation, drops muted text below 4.5:1 | Map independent dark semantic tokens and verify contrast separately in both themes |
| 11 | **Linear sRGB color-mix state shades** | Shifts yellows muddy brown, greens dark swamp, picks black ink on mid-blue buttons, and produces harsh iron-wireframe borders when `3:1` focus contrast is forced onto resting dividers | Delegate tonal ramps to official engines (`MUI` HCT `createTheme`, `Ant Design v5` `SeedToken`, `Radix`/`OKLCH`, `Vant 4`, `Element Plus`) and keep subtle resting borders soft |
| 12 | **Rasterized UI mockups / text-baked AI images** | Fake buttons, garbled copy, unaccessible text, and blurry scaling ruin product usability | Use optional `image-generator` strictly for text-free, watermark-free 3D/optical artwork at repo-relative paths; build all UI controls and text with real accessible DOM components |
