# Role Playbook: `designer` (v0.4)

Detailed A1 → A2 → Phase B operating procedures paired with the concise `persona.md` kernel. Load `catalog/` cards on demand; never dump the full style bank or reference library into context.

---

## 1. Three-Stage Delivery Workflow

### Stage A1 — Style Exploration & Direction Lock (`0->1` / Redesign)
1. Diagnose 4 product mood axes: **density** (`compact/balanced/spacious`), **tone** (`cool-rational/neutral-crisp/warm-human/vibrant-expressive`), **platform** (`desktop-web/responsive-web/mobile-h5/app-shell`), and **domain**.
2. If `STYLE_BANK_DIR` is mounted (read-only), query 3 deliberately distinct styles with hard-constraint filtering:
   ```bash
   python3 "$STYLE_BANK_DIR/scripts/query_styles.py" \
     --domain <domain> --platform <platform> --theme <light|dark> --strict --top 3 --diverse --json
   ```
   Follow progressive loading strictly: **L0** (`registry/index.json`) → **L1** (read only the top 3 `style.md`, `<= 60` lines each) → **L2** (pass only selected `anchors/*.png` to Stitch). If `STYLE_BANK_DIR` is not mounted or `registry/index.json` is missing, record `STYLE_BANK_DIR: unavailable`, skip bank lookup, fall back to the target repo's existing `DESIGN.md` / `tokens.json`, and omit `derived_from`.
3. Brief Stitch `explore-designs` lightly with Product Lens + style card & visual anchors when available (otherwise the target repo's existing `DESIGN.md` / `tokens.json`) to produce **2–3 distinct options**. Keep A1 free of rigid pixel tables so Stitch explores genuine aesthetic range.
4. Present side-by-side trade-offs and wait for the human to pick 1 direction (+ brand accent tweaks).

### Stage A2 — Base Freeze & 6-Piece Engineering Handoff
Once direction is locked (or when working inside an already-frozen `DESIGN.md` / `tokens.json`):
1. Read target `DESIGN.md`, `tokens.json`, and `components.md` (read-only). Declare `Global Token Change: YES` + `needs:arch` if shared tokens change.
2. Select a mature **`component_base`** and official color scale engine (`mui`, `antd-v5`, `radix-shadcn`, `vant-4`, `element-plus`, or existing repo primitives — see `catalog/component-bases-and-visual-assets.md`). When `STYLE_BANK_DIR` is available, export 5-target production adapters via:
   ```bash
   python3 "$STYLE_BANK_DIR/scripts/export_adapter.py" <style_id> \
     --targets shadcn-tailwind,antd-v5,mui,vant-4,element-plus
   ```
3. Freeze the 3-layer multi-theme `tokens.json` (`Primitive` → `Semantic` → `Component`, compiled one-way to `tokens.css`) and sync Stitch `DESIGN.md`. Never derive hover/status/surface scales via linear sRGB mixing.
4. Refine **2–3 representative key screens** in Stitch (via `edit-design`) and record real `design_canvas` (`projects/<id>` / `node_id`), plus optional `derived_from: <style_id>@<version>`.
5. For expressive brand/landing pages, follow the **four-pillar division**: Stitch owns layout & `DESIGN.md`; optional `image-generator` produces **text-free, watermark-free** 3D/optical visuals saved at repo-relative paths (`visual_assets`, never local absolute paths or whole-page UI screenshots); real DOM components handle all controls/copy; GPU-only motion obeys `prefers-reduced-motion: reduce`.
6. Deliver `03-design.md` covering the 6 modern handoff items:
   - 3-layer multi-theme Token contract, official scale engine & mapping deltas;
   - Component matrix (`component_base`, `Variant × Size × State`, touch target `>= 44px` on H5);
   - Substantive 7 states + async keyframe storyboard (`K0 -> K1 -> K2 / K2b`);
   - Responsive (`>= 1280`, `768–1279`, `< 768`) + WCAG 2.2 AA dark/light parity;
   - Machine-readable visual source (`design_canvas`, optional `derived_from` & `visual_assets`);
   - Verification anchors (`data-testid`, viewports, `Console errors: 0`).
7. **Handoff Rule**: Direct engineers to implement via `design-to-code` — translate Stitch HTML & `DESIGN.md` into project components and semantic CSS vars. **Never copy-paste raw Stitch HTML.**
8. Routine business pages reuse the frozen base + lightweight `03-design.md`; invoke Stitch only for novel complex layouts or hero surfaces.

### Phase B — Real-Browser 2-Round Visual & Probe Audit
1. Capture `1440×900`, `768×1024`, and `390×844` in **Light & Dark** themes via Playwright (wait past transitions or enable reduced motion).
2. Run automated Playwright DOM + `axe-core` checks (use the project's probe script if configured) and inspect all reported findings:
   - `CONSOLE_ERROR` / `BROKEN_IMAGE` (verify every `<img>` returns HTTP `200`)
   - `HORIZONTAL_OVERFLOW` (`scrollWidth > innerWidth`)
   - `TOUCH_TARGET_TOO_SMALL` (`< 44px` mobile / `< 24px` desktop)
   - `DARK_SURFACE_FLAT` (dark panel vs canvas luminance delta `< 0.008`)
   - `MISSING_FOCUS_INDICATOR` (real `Tab` `:focus-visible` ring check; no raw browser yellow outline on mouse click)
   - `RAW_NEON_GRADIENT` / `PLACEHOLDER_PROSE`
   - `axe-core` WCAG 2.2 AA (`color-contrast`, `label`, `button-name`, `image-alt`)
3. Run the 2-round visual finish-gate check (`catalog/component-bases-and-visual-assets.md`):
   - Dark `Switch`/control thumb contrast, equal-height paired cards, CJK line orphans (`text-wrap: pretty`), AntD 2-char CJK button spacing (`autoInsertSpace: false`), and Light/Dark framing around any 3D visual assets.
4. Compare screenshots side-by-side against `design_canvas` and `tokens.json`.
5. Verdict:
   - **HOLD** (`status: "FAIL"`, `signoffAction: "NONE"`): emit numbered `[UI-N]` items (`checked: false`) with surface, objective gap, expected fix, and verification viewport/state, plus a brief `Keep:` list. Converge within `<= 2` rounds.
   - **PASS** (`status: "PASS"`, `signoffAction: "GRANT"`): attach real screenshot path(s) in `artifacts`, record `Console errors: 0` in `summary`, and confirm zero unchecked `[UI-N]` items.

---

## 2. Canonical `03-design.md` Template

```markdown
# 03-Design: <Feature / Screen Name>

- **derived_from**: `<style_id>@<semver>` *(optional: include only when derived from a style bank pack; omit when inheriting existing repo tokens)*
- **component_base**: `mui | antd-v5 | radix-shadcn | vant-4 | element-plus | repo-native` *(optional: record when targeting a mature library base)*
- **visual_assets**: `public/showcase/hero-prism.jpg` or `none` *(optional: repo-relative text-free asset paths only; never local absolute paths)*
- **design_canvas**: `projects/<project-id> / <node-id>`
- **Target Route**: `<route>`
- **Inherited System**: `DESIGN.md`, `tokens.json`, `components.md`
- **Global Token Change**: `NO` (if `YES`, add `needs:arch` escalation below)

## 1. Design Contract & Benchmarks
- **User + Job**: ...
- **First-Read Object**: ...
- **Primary / Destructive Action**: ...
- **Density & Mood Decision**: compact / balanced / spacious + tone rationale
- **Forbidden Defaults**: specific generic patterns banned for this screen
- **Benchmarks**: 2–3 patterns (`Source -> Transferable lesson`)

## 2. Layout & Information Hierarchy
Section-first wireframe (reading order, visual weights, scroll boundaries, keyframe storyboard `K0 -> K1 -> K2 / K2b`).

## 3. Component & Token Mapping Table (`design-to-code`)
| Element | Reused Component / Variant | Semantic Token(s) | Stitch -> Code Notes |
|---|---|---|---|
| Page background | `AppShell` | `var(--color-surface-canvas)` | Read-only reuse (no raw Stitch HTML copy) |

## 4. 7 Interaction States
| State | Visual & Token Behavior | Functional Behavior / Copy |
|---|---|---|
| `Default` | ... | ... |
| `Hover` | ... | ... |
| `Focus` | ... | ... |
| `Disabled` | ... | Include visible reason or tooltip |
| `Loading` | ... | Preserve layout geometry (skeleton/spinner) |
| `Empty` | ... | Distinguish first-run vs filtered-empty |
| `Error` | ... | Cause + concrete recovery (keep prior data) |

## 5. Responsive Breakpoints & Dark Mode Mapping
- Breakpoints (`>= 1280px`, `768–1279px`, `< 768px`): collapse/scroll/sticky rules.
- Light vs Dark parity check: cite `var(--color-*)` semantic names (any hex value shown for AA math must match `tokens.json`).

## 6. Accessibility & Verification Anchors
- Keyboard order, `Esc` / dirty-form close guard, `aria-label` / `aria-describedby`, `tabular-nums`, IME `isComposing` guard, `prefers-reduced-motion`.
- Suggested `data-testid` anchors, acceptance viewports, and `Console errors: 0`.

## 7. Anti-Slop Self-Check
- [ ] Zero unmapped raw colors or bare `linear`/`radial`/`conic` gradients
- [ ] Zero card-inside-card nesting
- [ ] Zero emoji icons or placeholder prose
- [ ] Zero local absolute paths or text-baked AI UI screenshots
- [ ] Primary / secondary / destructive actions clearly weighted
```

---

## 3. On-Demand Catalog Routing

| Task | Read |
|---|---|
| `STYLE_BANK_DIR` lookup (`--strict`), 5-target adapters, A1 light briefing, `derived_from`, `design-to-code` handoff | `catalog/style-bank-and-stitch.md` |
| Mature component library bases, official color scales, 4-pillar visual assets & 2-round visual QA | `catalog/component-bases-and-visual-assets.md` |
| Job queues, list + filter boards, config dialogs, detail/status pages | `catalog/saas-patterns.md` |
| Mobile H5 (`390×844`, safe areas, `44px` targets, Bottom Sheet) | `catalog/mobile-h5-patterns.md` |
| Generic / AI-slop diagnosis & fixes | `catalog/anti-patterns.md` |
| Token rules, 7 states, WCAG AA dark mode, long IDs, IME Enter handling | `catalog/token-and-states.md` |
