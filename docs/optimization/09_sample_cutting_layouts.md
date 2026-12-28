# 09 — Sample Cutting Layouts

Representative standalone SVG layouts generated from exact solver coordinates via `svg_renderer.render_result_svg()`:

| File | Scenario | Sheets | Pieces | Yield % | Util % (w/ Remnants) | Kerf / Trim |
|------|----------|--------|--------|---------|----------------------|-------------|
| [samples/scenario_a.svg](./samples/scenario_a.svg) | A — Basic Clear 8 mm (`3200×2600`) | 2 | 20/20 | 70.19% | 94.41% | 3 mm / 0 mm |
| [samples/scenario_b.svg](./samples/scenario_b.svg) | B — Mixed sheet sizes (VSBP) | 2 | 18/18 | 86.09% | 92.79% | 3 mm / 0 mm |
| [samples/scenario_c.svg](./samples/scenario_c.svg) | C — Existing remnants + raw sheets | 2 | 13/13 | 83.88% | 89.38% | 3 mm / 0 mm |
| [samples/scenario_d.svg](./samples/scenario_d.svg) | D — Rotation restrictions (`↻` indicator) | 2 | 4/4 | 50.21% | 92.92% | 3 mm / 0 mm |
| [samples/scenario_e4.svg](./samples/scenario_e4.svg) | E4 — Kerf 4 mm + Edge Trim 15 mm | 1 | 12/12 | 88.94% | 91.65% | 4 mm / 15 mm |

## Visual Legend

- **Solid dark border:** Original raw sheet / remnant boundary.
- **Amber band:** Edge trim loss region (non-usable outer margin).
- **Dashed gray rectangle:** Usable interior cutting region.
- **Colored rectangles:** Placed pieces with `piece_id`, placed dimensions, and `↻` when rotated 90°.
- **Green dashed rectangles:** Reusable remnants meeting configured `min_remnant_width_mm`, `min_remnant_height_mm`, and `min_remnant_area_m2`.
- **Diagonal-hatched gray rectangles:** Scrap below remnant reuse thresholds.
- **Solid red / dashed blue / dashed purple lines:** Actual guillotine cuts from the solver tree (stage 1 / stage 2 / stage 3+).

> These SVGs are development inspection tools only. The interactive ERPNext Cutting Plan UI is intentionally out of scope for OPT-1.
