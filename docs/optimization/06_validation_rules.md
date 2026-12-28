# 06 — Independent Validation Rules

`glass_factory/glass_factory/optimization/validator.py` operates strictly outside all solver adapters and never imports `packingsolver` or `frappe`.

## Checks Executed (`ValidationReport.checks_run`)

1. **`input_fingerprint`**: result fingerprint matches `opt_input.input_fingerprint`.
2. **`auto_approval_guard`**: `result.approved` must be `False`.
3. **`sheet_references_and_quantities`**:
   - Unique non-empty `sheet_instance_id`.
   - Every `source_sheet_id` exists in `opt_input.sheets` and has matching `material_key`.
   - Original and trimmed usable dimensions match source sheet + trims within `1e-6 mm`.
   - Total sheet instances per `source_sheet_id` do not exceed `available_qty`.
4. **`piece_accounting_and_dimensions`**:
   - Unique `placement_id` and `(piece_id, unit_index)`.
   - Every `piece_id` exists and matches group `material_key`.
   - `original_width_mm` / `original_height_mm` preserved verbatim.
   - Placed dimensions match original dimensions (unrotated or rotated).
   - Rotation restrictions enforced (per-piece override > global `allow_rotation`).
   - Business references (`cutting_job_row_ref`, `sales_order`, `sales_order_item`) preserved.
   - Placed count `<= qty`; shortfall equals `unplaced_pieces` count exactly.
5. **`boundaries_overlaps_and_kerf`**:
   - Every piece with coordinates lies strictly inside `[usable_x, usable_x + usable_w] × [usable_y, usable_y + usable_h]`.
   - Zero pairwise overlap between placements.
   - Pairwise orthogonal gap `>= kerf_mm` when projections overlap.
   - Remnants/scrap lie inside sheet bounds, do not overlap pieces or each other, and `reusable_remnant` rectangles satisfy `min_remnant_width_mm`, `min_remnant_height_mm`, and `min_remnant_area_m2`.
6. **`guillotine_cut_tree`**:
   - Exactly one root matching full sheet dimensions; usable node matching trimmed bounds.
   - Trim nodes do not overlap usable interior.
   - Every internal split is strictly edge-to-edge, alternates vertical/horizontal by stage, stays inside parent bounds, has zero sibling overlap, and respects `gap >= kerf_mm`.
   - Stage depth respects configured `guillotine_stages` (allowing `+1` for PackingSolver `NonExact` trailing trim).
   - Every `PiecePlacement` matches exactly one piece leaf node; every `GuillotineCut` references a valid internal cut node.
7. **`area_reconciliation`**:
   - No negative area buckets.
   - Per-sheet and global reconciliation error `<= 1e-4 m²`.
   - Summary totals equal sums across `used_sheets`.
   - `material_utilization_percent + waste_percent == 100%` (within `0.05%`).

## Shop-Floor Readiness Gate

```python
shop_floor_ready = is_valid and is_complete and has_guillotine_evidence
```

Any solution missing a verified guillotine cutting tree (such as Phase A `result.json` or `cop_parser` coordinate-only output), any partial solution, or any invalid solution has `shop_floor_ready = False`.

## Status Taxonomy (`OptimizationStatus`)

- `valid_complete`: valid, all required pieces placed.
- `valid_partial`: valid, subset of pieces placed (never auto-approved).
- `infeasible`: no feasible solution exists (proven by precheck or solver).
- `invalid_output`: validation failed (overlap, kerf violation, mismatch, etc.).
- `timeout_with_incumbent`: solver hit time limit and returned a validated feasible incumbent.
- `timeout_no_solution`: solver hit time limit without finding a feasible solution.
- `provider_unavailable`: provider disabled or optional dependency missing.
- `execution_error`: unexpected provider exception.
- `awaiting_external_result`: async external provider (`COP`) exported request payload.
- `manual_required`: `Manual` workflow selected.
