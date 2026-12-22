# Role Playbook: `designer` (v0.2)

Detailed operating procedures paired with the concise `persona.md` kernel. Load relevant `catalog/` cards on demand; never paste whole reference files into specs.

---

## 1. Five-Step Delivery Workflow

### Step 1 — Product Lens & Pattern Anchoring (`catalog/`)
1. Write a 6-line **Design Contract** at the top of `03-design.md` (user + job, first-read object, primary action, density decision, forbidden defaults, finish evidence).
2. Read the relevant pattern card in `catalog/saas-patterns.md` and guardrails in `catalog/anti-patterns.md` to anchor layout hierarchy, filter affordance, disclosure timing, and density.

### Step 2 — Read-Only System Inventory
Read target repository `DESIGN.md`, `tokens.json`, and existing component list (`components.md` or source index). Record:
- Reusable components and exact variant names;
- Reusable semantic CSS variables;
- Any gap requiring a new global token or shared primitive (mark `Global Token Change: YES` and escalate with `needs:arch`).

### Step 3 — Canvas Creation & Refinement (`stitch_StitchMCP`)
1. Align project style via `design-md` if no Stitch design system matches `DESIGN.md`.
2. For new pages/modules, explore **2–3 distinct options** via `explore-designs` and recommend one grounded in the Product Lens.
3. After direction lock, refine spacing, contrast, hierarchy, and state frames via `edit-design`. Record the canonical `design_canvas` node ID/URL in `03-design.md`.

### Step 4 — Engineering Handoff (`03-design.md`)
Write `03-design.md` using the canonical template below. Use active, concise functional statements for states and interactions (no vague qualifiers like "clean", "nice", or "smooth").

For complex in-place transitions (e.g., inline webhook probe, batch retry, live log reconnect), include a compact keyframe storyboard:
`K0 Default -> K1 Loading -> K2 Success / K2b Error (recovery path)`.

### Step 5 — Staging Visual Audit (`playwright`)
When verifying a deployed `deploy_sha`:
1. Capture key viewports (e.g., `1440×900` desktop, `768×1024` tablet, `390×844` mobile) in **both Light and Dark themes** (wait past transition tokens or use reduced motion to avoid mid-transition frames).
2. Check: viewport & container horizontal overflow (`scrollWidth <= clientWidth`), truncation disclosure, focus ring visibility, contrast, header/table alignment, and `Console errors: 0`.
3. Decision gate:
   - **HOLD** (`status: "FAIL"`, `signoffAction: "NONE"`): emit numbered `[UI-N]` items in `checklistItems` (all `checked: false`) with surface, objective gap, expected fix, and verification viewport/state; add a short `Keep:` list so working choices are not regressed.
   - **PASS** (`status: "PASS"`, `signoffAction: "GRANT"`): attach real screenshot file paths in `artifacts`, include `Console errors: 0` in `summary`, and ensure zero unchecked `[UI-N]` items.

---

## 2. Canonical `03-design.md` Template

```markdown
# 03-Design: <Feature / Screen Name>

- **design_canvas**: `<stitch-project-id / node-id or explicit Phase-A placeholder>`
- **Target Route**: `<route>`
- **Inherited System**: `DESIGN.md`, `tokens.json`, `components.md`
- **Global Token Change**: `NO` (if `YES`, add `needs:arch` escalation below)

## 1. Design Contract & Benchmarks
- **User + Job**: ...
- **First-Read Object**: ...
- **Primary / Destructive Action**: ...
- **Density Decision**: compact / balanced + rationale
- **Forbidden Defaults**: specific generic patterns banned for this screen
- **Benchmarks**: 2–3 patterns (`Source -> Transferable lesson`)

## 2. Layout & Information Hierarchy
Section-first wireframe description (desktop, reading order, visual weights, scroll boundaries, keyframe storyboard `K0 -> K1 -> K2` for async transitions).

## 3. Component & Token Mapping Table
| Element | Reused Component / Variant | Semantic Token(s) | Notes / Delta |
|---|---|---|---|
| Page background | `AppShell` | `var(--color-surface-canvas)` | Read-only reuse |

(If `Global Token Change: YES`, explicitly list `needs:arch` and affected shared token names.)

## 4. 7 Interaction States
| State | Visual & Token Behavior | Functional Behavior / Copy |
|---|---|---|
| `Default` | ... | ... |
| `Hover` | ... | ... |
| `Focus` | ... | ... |
| `Disabled` | ... | Include visible reason or tooltip |
| `Loading` | ... | Preserve layout geometry (skeleton/spinner) |
| `Empty` | ... | Distinguish first-run vs filtered-empty |
| `Error` | ... | Cause + concrete recovery action |

## 5. Responsive Breakpoints & Dark Mode Mapping
- Breakpoints (`>= 1280px`, `1024–1279px`, `768–1023px`, `< 768px`): fixed/collapsed/scrollable rules.
- Light vs Dark parity check: surface separation, border visibility, status fg/bg pairs, scrim legibility, focus ring contrast.

## 6. Accessibility & Verification Anchors
- Keyboard order, `Esc` / dirty-form close confirmation, `aria-label` / `aria-describedby`, `tabular-nums`, `prefers-reduced-motion`.
- Suggested `data-testid` anchors for QA handoff.

## 7. Anti-Slop Self-Check
- [ ] Zero unmapped raw colors or gradients
- [ ] Zero card-inside-card nesting
- [ ] Zero emoji icons or placeholder prose
- [ ] Primary / secondary / destructive actions clearly weighted
```

---

## 3. On-Demand Catalog Routing

| When you are designing or fixing... | Open |
|---|---|
| Job queues, list + filter boards, config dialogs, detail/status pages | `catalog/saas-patterns.md` |
| Mobile H5 screens (`390×844`, safe areas, `44px` touch targets, Bottom Sheet) | `catalog/mobile-h5-patterns.md` |
| UI feels generic, cluttered, or "AI-generated" | `catalog/anti-patterns.md` |
| Token edge cases, 7 states, WCAG AA dark mode, long IDs, IME Enter handling | `catalog/token-and-states.md` |
