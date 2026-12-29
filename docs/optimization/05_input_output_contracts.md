# 05 — Standardized Input and Output Contracts

All contracts are defined as typed Python dataclasses in `glass_factory/glass_factory/optimization/models.py` with deterministic `.to_dict()` JSON serialization.

## Axis Convention

To remain 100% consistent with existing `Cutting Job` and `GlassOptimizer` Phase A schemas:
- `Cutting Job.length_mm` maps to `width_mm` (**X axis**).
- `Cutting Job.width_mm` maps to `height_mm` (**Y axis**).
- `Cutting Job` dimensions are used **verbatim** — finished dimensions and processing allowances are never reinterpreted.

## Fractional Millimetre Policy

PackingSolver operates on integer coordinates (`int64_t`). `input_builder.determine_geometry_scale()` uses exact `Decimal` arithmetic:
- **All integer mm values** (e.g., `3200`, `3.0`, `0`) → `scale = 1` (1 unit = 1 mm).
- **Exact 0.1 mm increments** (e.g., `3.5`, `10.5`, `1200.2`) → `scale = 10` (1 unit = 0.1 mm). Output coordinates are divided back by `scale`.
- **Finer than 0.1 mm** (e.g., `1200.25`) → raises `OptimizationInputError` explicitly. Values are **never silently truncated with `int()`**.

## Input Contract (`OptimizationInput`)

- `request_id`: unique optimization request ID (suffixed `-G1`, `-G2` when split by material).
- `job_reference`: `Cutting Job` name.
- `company`: operating company.
- `provider`: selected provider (`Manual`, `PackingSolver`, `COP`).
- `material`: `MaterialSpec(glass_type, thickness_mm, color_or_tint)` → canonical `material_key` (e.g., `CLEAR-8MM`). Incompatible materials are strictly separated into distinct `OptimizationInput` groups.
- `sheets`: list of `SheetInput` (`sheet_id`, `item_code`, `material`, `width_mm`, `height_mm`, `available_qty`, `source_type` = `Raw Sheet` | `Remnant`, `warehouse`, `batch_no`, `source_row_ref`, optional `material_cost`, optional per-side trims).
- `pieces`: list of `PieceInput` (`piece_id`, `width_mm`, `height_mm`, `qty`, `material`, `allow_rotation` = `bool | None`, `cutting_job_row_ref`, `sales_order`, `sales_order_item`, `glass_specification`, `item_code`, `cut_wip_item`, `label`, `processing_flags`).
- `constraints`: `CuttingConstraints` (`kerf_mm`, `edge_trim_mm`, `guillotine_stages`, `allow_rotation`, `min_remnant_width_mm`, `min_remnant_height_mm`, `min_remnant_area_m2`, `time_limit_sec`, `prefer_existing_remnants`, `first_cut_orientation`).
- `input_fingerprint`: canonical SHA-256 hex digest over `(job_reference, company, material, sheets, pieces, constraints)`.

## Output Contract (`OptimizationResult`)

- **Metadata**: `request_id`, `provider`, `solver_version`, `input_fingerprint`, `status`, `optimality_status`, `execution_duration_sec`, `warnings`, `errors`, `approved` (always `False`), `raw_solver_metadata`.
- **`used_sheets`**: list of `UsedSheet` instances (one per physical consumed sheet, expanding solver `copies`). Tracks `original_*` and `usable_*` geometry, all 6 area buckets, `first_cut_orientation`, `guillotine_stages_used`.
- **`placements`**: list of `PiecePlacement` with `placement_id`, `piece_id`, `unit_index`, `sheet_instance_id`, `source_sheet_id`, `x_mm`, `y_mm`, `width_mm`, `height_mm`, `original_width_mm`, `original_height_mm`, `rotated`, `placement_sequence`, and full business references.
- **`cutting_trees`**: `dict[sheet_instance_id, list[CuttingTreeNode]]` preserving the exact guillotine tree (`sheet`, `trim`, `usable`, `cut`, `piece`, `remnant`, `scrap`).
- **`cutting_instructions`**: ordered `list[GuillotineCut]` derived via DFS pre-order traversal of each sheet's cut tree (never fabricated from placement order).
- **`remaining_rectangles`**: all leftover rectangles across all used sheets classified as `reusable_remnant` (`reusable=True`) or `scrap` (`reusable=False`).
- **`unplaced_pieces`**: exact per-`piece_id` shortfall counts.
- **`validation_report`**: attached by `OptimizationService` via independent `validator.py`.
- **`external_request`**: populated for async providers (e.g., exact Phase A `job.json` for `COP`).

## Area Reconciliation & Metric Definitions

All areas are reported in square metres (`m²`, rounded to 6 decimals), reconciling with zero double counting (`tolerance = 1e-4 m²`):

$$\text{total\_source\_area\_m2} = \text{useful\_piece} + \text{reusable\_remnant} + \text{scrap} + \text{kerf\_loss} + \text{trim\_loss} + \text{other\_unusable}$$

- **`total_cutting_losses_area_m2`** = `kerf_loss + trim_loss + other_unusable`
- **`total_waste_area_m2`** = `scrap + total_cutting_losses`
- **`production_yield_percent`** = `useful_piece / total_source * 100`
- **`material_utilization_percent`** = `(useful_piece + reusable_remnant) / total_source * 100`
- **`waste_percent`** = `total_waste / total_source * 100` (equals `100 - material_utilization_percent`)
