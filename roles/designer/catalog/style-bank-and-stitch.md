# Style Bank, A1 Exploration & Stitch `design-to-code` Card

Use this card for `0->1` brand direction (Stage A1), base freeze (`derived_from` & adapters), and engineering handoff (Stage A2).

---

## 1. Read-Only Style Bank Query (`STYLE_BANK_DIR`)
Never write to `STYLE_BANK_DIR` and never load all packs into context. Follow **L0 → L1 → L2**:

1. **L0 index query** (enforce hard platform/theme constraints and pick 3 intentionally diverse styles):
   ```bash
   python3 "$STYLE_BANK_DIR/scripts/query_styles.py" \
     --domain dev-tools \
     --platform responsive-web \
     --theme dark \
     --strict \
     --top 3 --diverse --json
   ```
2. **L1 grammar read**: Open only the 3 matched `packs/<id>/style.md` files (`<= 60` lines each).
3. **L2 visual anchors**: Pass only the chosen pack's `anchors/*.png` to Stitch `explore-designs`. Never copy third-party screenshots into public repositories.

If `STYLE_BANK_DIR` is not mounted or `registry/index.json` is missing, note `STYLE_BANK_DIR: unavailable` honestly and fall back to the target repo's existing `DESIGN.md` / `tokens.json`.

---

## 2. Stage A1 Light-Briefing Discipline (Google Stitch)
- Give Stitch: Product Lens (who/what/primary action), domain copy hints, 1 chosen style card (`style.md`), and optional visual anchor PNG(s).
- **Do NOT** paste giant CSS variable tables or pixel-locking checklists into A1 exploration prompts — that flattens creative hierarchy.
- Request **2–3 distinct options** with clear trade-offs and recommend 1 option. Pause for human pick + brand tweaks before Stage A2.

---

## 3. Provenance (`derived_from`), Adapters & Base Freeze
In `03-design.md`, record:
- `derived_from`: `<style_id>@<semver>` (optional, e.g., `radix-themes-docs@1.0.0`). Include only when derived from a real style bank pack; omit this line when falling back to an existing project `DESIGN.md` / `tokens.json`.
- `component_base`: optional mature library base (`mui`, `antd-v5`, `radix-shadcn`, `vant-4`, `element-plus`, or `repo-native`).
- `design_canvas`: real Stitch `projects/<project-id>` / `node_id` (no `pending:` / `TBD` placeholders unless explicitly marked `SPEC_ONLY`).

Keep `tokens.json` 3-layered (`primitive` → `semantic.<theme>` → `component`), compiled one-way into `tokens.css`. When exporting theme configs for mature component libraries from the style bank, run:
```bash
python3 "$STYLE_BANK_DIR/scripts/export_adapter.py" <style_id> \
  --targets shadcn-tailwind,antd-v5,mui,vant-4,element-plus
```
For expressive brand/landing pages needing bespoke 3D or optical visuals, load `catalog/component-bases-and-visual-assets.md` and follow the four-pillar division.

---

## 4. `design-to-code` Handoff Checklist
- Map every Stitch region to an existing or mature-library component (`AppShell`, `DataTable`, `Dialog`, `Tabs`, `Switch`, `Badge`, `Button`) and semantic CSS var (`var(--color-*)`).
- **Forbidden**: Direct copy-paste of raw Stitch HTML/inline hex styles into production React/Vue code.
- Freeze the core shell + multi-theme tokens + 2–3 representative screens first; let subsequent routine pages reuse the frozen system with lightweight `03-design.md`.
