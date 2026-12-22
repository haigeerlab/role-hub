# Mobile H5 Patterns (`D4` / C-End Class)

On-demand card for mobile-first H5 screens (`390×844` baseline, `360×800` compact/fold outer screen).

## 1. Viewport, Safe Areas & Zero Horizontal Overflow
- Design primarily for **`390×844`**, verify compact fit down to **`360×800`**.
- Use **`min-h-dvh`** (never rigid `100vh`) so mobile browser chrome collapse never clips bottom actions.
- Reserve **`env(safe-area-inset-top)`** on sticky top bars and **`env(safe-area-inset-bottom)`** on bottom Tab Bars / sticky CTA bars / sheets.
- Guarantee zero page-level horizontal overflow (`document.documentElement.scrollWidth <= window.innerWidth`).

## 2. Thumb Zone & 44px Touch Targets
- Every tappable control (tabs, filter trigger, chip dismiss, card CTA, sheet close, bottom nav item) MUST meet **`>= 44×44 CSS px`** hit area with **`>= 8px`** gap between adjacent targets.
- Place primary navigation and primary conversion CTA inside the lower thumb zone; keep destructive actions separated and confirmed.
- Never rely on `Hover` to reveal primary actions or essential metadata.

## 3. Bottom Sheet Over Desktop Dialog
- Use a **Bottom Sheet** (anchored bottom overlay, subtle drag handle, fixed header + `×` close button, independently scrollable body, sticky action footer with safe-area padding, dimmed backdrop) for filters, sorting, reservation/booking, sharing, and compact forms.
- Never squeeze multi-column desktop modals into a narrow mobile viewport.
- Support backdrop tap / `×` / `Esc` close with focus restoration; guard unsaved form edits.

## 4. Horizontal Rails & Above-the-Fold Discipline
- Keep category Tabs and filter Chips on a **single horizontally scrollable rail** (`overflow-x: auto`, subtle trailing peek to signal scrollability) without widening the page container.
- Show **at least 2 core content cards** above the fold at `390×844` — avoid oversized decorative hero banners, neon gradients, and card-inside-card nesting.
- Lock media covers to an explicit **`aspect-ratio`** (e.g., `16/9`) with geometry-matching `Skeleton` placeholders to prevent CLS.
- Use `var(--font-mono)` + `tabular-nums` for live viewer counts, countdowns, and timestamps; pair status dot/icon with text label (never color alone).

## 5. Soft Keyboard & Weak Network Resilience
- When an input receives focus, ensure scroll padding keeps it clear of sticky top/bottom bars and soft keyboards; guard CJK IME `event.isComposing` on `Enter`.
- On refresh failure or weak network, **preserve previously loaded feed items** and display a lightweight retry `AlertBanner` rather than blanking the screen.
- Distinguish `first-run` empty state from `filtered-empty` (with one-tap reset).

## 6. Stitch Mobile Output Spec
- When invoking `stitch_StitchMCP`, explicitly request **`MOBILE` `390×844` portrait** screens (`deviceType: MOBILE`) — never reuse desktop proportions.
- Generate 2 complementary frames (e.g., **Frame 1**: Light primary feed; **Frame 2**: Bottom Sheet expanded state or Dark-theme parity frame) and record real `projects/<id>` and `node_*` IDs in `03-design.md`.
