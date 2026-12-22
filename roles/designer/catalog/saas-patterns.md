# B2B SaaS Operational Screen Patterns

Distilled from `ui-ux-pro-max-skill` (`52f80ca`, Minimalism/Swiss + Data-Dense Dashboard + Dark Mode) and operational console benchmarks.

---

## Pattern A: High-Density List & Filter Board (`D1` class)
- **Hierarchy**: Flat `KpiStrip` (vertical hairline dividers, never 4 oversized shadowed hero cards) → compact `FilterBar` with active removable chips → contextual bulk-action bar (appears only when `selection.length > 0`) → `DataTable` inside its own horizontal scroll wrapper → right slide-over `Drawer` for quick preview.
- **Scannability**:
  - Use `var(--font-mono)` + `tabular-nums` for IDs, durations, counts, and timestamps.
  - Pair status dots/icons with short text labels (never color-only).
  - Row click opens preview drawer; exclude checkbox and row-action hit areas from row navigation.
- **Two-state empty discipline**:
  - `first-run`: concise explanation + primary create/import CTA.
  - `filtered-empty`: name active filter count + explicit "Clear all filters" button.
- **Partial batch eligibility**: When selected rows mix eligible/ineligible states, disable ineligible targets gracefully and state exact counts (`Retry 3 eligible (2 running skipped)`).
- **Stale refresh safety**: On background refresh failure, keep previous rows visible and show an inline retry `AlertBanner` rather than blanking the table.

## Pattern B: Complex Configuration `<dialog>` Form (`D2` class)
- **Geometry**: Native `<dialog>.showModal()` with **fixed header + independently scrolling body + sticky footer**. Never let action buttons scroll out of reach. Narrow screens (`< 768px`) expand cleanly to full-viewport sheet with safe insets.
- **Progressive grouping**: Separate `Basics` → `Match Conditions (AND/OR)` → `Target & Retry` → `Inline Probe` with subtle dividers and section titles (never nested bordered cards).
- **Dynamic row rules**:
  - Condition rows (`1..10`): disable delete when only 1 row remains and expose reason.
  - Secret/Header values: masked by default with explicit show/hide toggle; edit mode shows placeholder reminder instead of echoing secret plaintext.
- **Inline probe keyframe**: `K0 Default ("Send test payload")` → `K1 Loading (disabled button + spinner, form stays editable or clearly locked)` → `K2 Success (HTTP 200 · 142ms)` / `K2b Error (HTTP 502 · timeout, preserve all inputs)`.
- **Dirty-state guard**: Clicking backdrop, `×`, or pressing `Esc` after edits triggers a lightweight confirm step before discarding.
- **Error discipline**: Inline field errors under inputs linked via `aria-describedby`; submit failure scrolls/focuses first invalid field; server 409/5xx renders top-of-body `AlertBanner` preserving entered data.

## Pattern C: Data Detail & Status Action Page (`D3` class)
- **Action weight separation**:
  - One `primary` CTA representing the next safe lifecycle step;
  - `secondary`/`ghost` utilities (`Copy SHA`, `Refresh`);
  - `danger` rollback visually isolated (right-aligned or separated by divider), requiring `<dialog>` confirmation with target version + impact + typed confirmation ID.
- **Lifecycle stepper**: Show `completed`, `in-progress`, `pending`, and `failed/halted` using distinct icon + border + label (never color alone).
- **Metadata & Tabs**: Compact `KeyValueGrid` (copyable monospace SHA) → underline `Tabs` (`Approvals`, `Changed Files`, `Live Logs`) with arrow-key navigation.
- **Log pane containment**: Fixed max-height monospace surface (`var(--color-surface-code)`) with **independent vertical and horizontal scroll** so long lines never push page width. Include pause-auto-scroll and reconnect banner that retains already received lines.
- **Terminal / unauthorized state**: Keep actions readable as disabled (not mysteriously vanished) when terminal or unauthorized, paired with explicit reason text.
