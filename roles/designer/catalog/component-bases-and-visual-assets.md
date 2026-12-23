# Component Library Bases, Official Color Scales & Bespoke Visual Assets Card

Use this card whenever freezing a production `component_base`, selecting an official color scale engine, or building expressive/brand landing pages with bespoke visuals.

---

## 1. Mature Component Library Bases & Official Color Scale Engines

Never hand-roll accessible core widgets (`Dialog`, `Tabs`, `Switch`, `Select`, `Drawer`) or generate state/hover/surface ramps via naive linear sRGB `mix()` — linear RGB shifts yellows into muddy brown, greens into dark swamp tones, and picks black ink on mid-blue buttons. Delegate color ramps to an official perceptual/semantic engine:

| Base (`component_base`) | Official Color Scale Engine | Key Integration Rules |
|---|---|---|
| **`mui`** | `createTheme()` (Material HCT tonal palette) | Keep native palette derivation; verify Light/Dark surface elevation contrast separately |
| **`antd-v5`** | `ConfigProvider` `SeedToken` native 10-step scale | Pass `button={{ autoInsertSpace: false }}` for CJK 2-char buttons; map soft `colorBorderSecondary` instead of forcing `3:1` focus-border onto resting inputs/cards |
| **`radix-shadcn`** | Tailwind / OKLCH semantic CSS variables | Verify Switch thumb & checked-track contrast in Dark mode (avoid white-on-white thumb) |
| **`vant-4`** | `--van-*` theme tokens | Enforce `>= 44×44px` hit areas, `min-h-dvh`, and `env(safe-area-inset-*)` |
| **`element-plus`** | `--el-color-*` official CSS variables | Keep native light/dark step derivation intact without hand-tweaked hover hex overrides |

When `STYLE_BANK_DIR` is mounted, export ready-to-import theme adapters via:
```bash
python3 "$STYLE_BANK_DIR/scripts/export_adapter.py" <style_id> \
  --targets shadcn-tailwind,antd-v5,mui,vant-4,element-plus
```

---

## 2. Four-Pillar Division for Brand / Vibrant / Landing Pages

Keep strict separation of responsibilities so aesthetic ambition never compromises engineering quality:

1. **Layout & Token Spec (`stitch_StitchMCP`)**: Generate 2–3 layout directions and a unified `DESIGN.md` (palette, type scale, spacing rhythm, section hierarchy).
2. **Bespoke Visual Assets (optional `image-generator` / Nano Banana)**: Use only for **text-free, watermark-free** 3D, optical, glass, or editorial artwork stored at **repo-relative paths** (e.g., `public/showcase/hero-prism.jpg`).
   - **Forbidden**: Rasterized full-page UI screenshots, baked-in text/logos, fake buttons/forms, or local absolute paths.
   - **Light/Dark backdrop parity**: Prefer substrate-matched assets. If Light mode temporarily reuses a dark-background 3D image, wrap it inside a subtle framed gallery mat rather than dropping a harsh black rectangle onto a light canvas.
3. **Interactive Controls & Typography (Real Component Library)**: Implement all navigation, `Tabs`, `Switch`, `Dialog`, pricing toggles, and forms with real accessible DOM components mapped to semantic tokens.
4. **Motion Discipline (GPU-Only + Accessible)**: Animate only `transform` and `opacity` (mesh aura drift, gentle float, scroll reveal, spotlight hover). Mandatory `@media (prefers-reduced-motion: reduce)` fallback preserving the final legible state.

---

## 3. 2-Round Real-Browser Visual Finish-Gate Checklist

Inspect real rendered screenshots across `1440×900`, `768×1024`, and `390×844` (Light & Dark) before requesting `GRANT`:

- [ ] **Control contrast**: Dark-mode `Switch` thumbs, checked states, disabled tooltips, and secondary buttons remain clearly distinguishable.
- [ ] **CJK typography & spacing**: Zero awkward single-character Chinese line orphans (`text-wrap: pretty` where supported); no unwanted auto-spaces inside 2-character CJK buttons (`AntD autoInsertSpace: false`).
- [ ] **Grid alignment**: Adjacent cards/columns align cleanly with equal height where paired; trust-strip logos use crisp geometric SVG marks (no bare text placeholders).
- [ ] **Focus ring polish**: Clicking buttons/tabs/theme toggles never leaves harsh browser-default yellow outlines; `:focus-visible` uses the semantic brand focus ring (`>= 3:1`).
- [ ] **Asset integrity**: Every `<img>` returns HTTP `200`, uses explicit `aspect-ratio` (zero CLS), has balanced framing in both Light and Dark modes, and references only repo-relative paths.
- [ ] **Runtime health**: `Console errors: 0` and zero failed network requests.
