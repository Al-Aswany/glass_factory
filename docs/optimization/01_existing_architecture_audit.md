# 01 — Existing Glass Factory Architecture Audit

## Scope

Full read-only audit of `/home/frappe/frappe-preprod-bench/apps/glass_factory` at commit `d91137aa6799cbe09ad649e150d163a9516da3f4` (`upstream/preprod`).

## 1. Current Manufacturing Workflow

1. **Selling & Specification (`Glass Product Specification`, `Quotation`, `Sales Order`)**:
   - Specifications generate deterministic `GLS-{TYPE}-{THICK}MM-{L}X{W}*` items via `item_resolver.py`.
   - Roles: `Raw Sheet`, `Cut WIP`, `Final`, `Remnant`, `Scrap`.
   - All roles except `Scrap` are batch-tracked (`has_batch_no = 1`).
   - Selling rows use area UOM (`Square Meter`) while stock UOM for cut/final glass is pieces (`Nos`).
2. **Cutting (`Cutting Job`)** *(exact DocType name is `Cutting Job`, not `Glass Cutting Job`)*:
   - Submittable DocType (`GF-CUT-.YYYY.-`) linking one or more submitted `Sales Order` rows (`Cutting Job Sales Order`).
   - Child table `pieces` (`Cutting Job Piece`) stores `sales_order`, `sales_order_item`, `glass_specification`, `raw_sheet_item`, `cut_wip_item`, `final_item`, `glass_type`, `thickness_mm`, `length_mm`, `width_mm`, `area_m2`, `processing_flags`, `qty_required`, `qty_assigned`, `qty_cut`.
   - Child table `source_sheets` (`Cutting Job Source Sheet`) stores `item_code`, `source_role` (`Raw Sheet` | `Remnant`), `warehouse`, `batch_no`, `length_mm`, `width_mm`, `qty_consumed`, `remnant_item`, `remnant_length_mm`, `remnant_width_mm`, `remnant_qty`, `calculated_waste_area_m2`, `scrap_qty`.
   - Area reconciliation (`cutting_area.py`): maintains 6-decimal balance `Raw Input = Produced Piece + Reusable Remnant + Calculated Waste`, tolerance `1e-4 m²` (1 cm²) for physical balance and `0.0005 m²` for 3-decimal ERPNext stock rounding.
   - Repack #1 (`stock_posting.py` -> `build_cutting_repack`): consumes `Raw Sheet`/`Remnant` batches from `raw_warehouse` (or remnant warehouse) and outputs `Cut WIP` (with `ensure_output_batch`), `Remnant` (with `ensure_remnant_batch`), and `Scrap` (area UOM, `ROUND_HALF_UP`).
   - Rate allocation (`stock_valuation.py` -> `GlassStockEntryMixin`): dynamically derives repack rates from source stock ledger values on every ERPNext recalculation (supports Landed Cost Vouchers).
3. **Processing (`Glass Processing Job`)**:
   - Submittable DocType (`GF-PROC-.YYYY.-`) converting `Cut WIP` -> `Final` via Repack #2 (`build_processing_repack`), optionally capitalizing internal processing costs into valuation.
4. **Reports**:
   - `Glass Cutting Yield and Waste Report`: 6-decimal balance, yield %, remnant %, waste %, utilization %, scrap cost, and reconciliation variance.
   - `Layout Visualizer`: 3-mode renderer — (1) COP tabular Excel coordinates SVG, (2) GlassOptimizer Phase A sheet assignments (no synthetic coords), (3) Manual plan summary (no fictional coords).
   - `Remnant Inventory`: visual proportional tiles and stock/value breakdown for `gf_glass_item_role = 'Remnant'`.

## 2. Existing COP & GlassOptimizer Findings

| Component | File(s) | Status | Contract / Behavior |
|-----------|---------|--------|---------------------|
| GlassOptimizer Phase A | `glass_factory/glass_factory/glass_optimizer.py` | Functional (file-based, gated on `enable_cop`) | Exports `{name}-optimization-job.json` (`cutting_job`, `material`, `kerf_mm`, `stock_sheets`, `pieces`) and imports `{name}-optimization-result.json` (`cutting_job`, `status`, `message`, `used_sheets`, `placed_pieces`, `remnants`, `waste_area_m2`). Private files only; no `frappe.db.commit()`. |
| Sample Contracts | `samples/CJ-0001-optimization-job.json`, `samples/CJ-0001-optimization-result.json` | Reference fixtures | Verified exact snake_case keys. |
| Optimization Child DocTypes | `Cutting Job Optimization Used Sheet`, `Cutting Job Optimization Placed Piece`, `Cutting Job Optimization Remnant` | Active | Populated via `_persist_import_to_db`; read by `build_cutting_repack` when `optimization_status == 'Imported'`. |
| COP Parser | `glass_factory/glass_factory/cop_parser.py` | Pure Python helpers | `parse_stock_diff`, `parse_tabular_files`, `parse_label`, `cross_validate`. Not wired to active form execution. |
| COP Child DocType | `Cutting Job COP File` (`file_type`: `Pieces`, `Stock Pre`, `Stock Post`, `Tabular`, `attached_file`, `sheet_index`) | Active (consumed by `Layout Visualizer`) | Used when tabular Excel files are manually attached. |
| Legacy COP Methods | `CuttingJob.generate_cop_files()`, `CuttingJob.process_result()` | **Dormant** | Explicitly throw `"COP generation is dormant in Phase 0."` / `"COP result processing is dormant in Phase 0."` even when `enable_cop=1`. |

## 3. Existing `Glass Factory Settings` Fields (Reused in OPT-1)

- `kerf_mm` (`Float`, default `3`) — **reused**, not duplicated.
- `min_remnant_area_m2` (`Float`, default `0.1`) — **reused**, not duplicated.
- `min_remnant_side_mm` (`Int`, default `100`) — **reused** for both width and height minimums, not duplicated.
- `enable_cop` (`Check`, default `0`) — **reused**, not duplicated.
- Permissions: `System Manager` and `Glass Manager` only.

## 4. Reusable Components

- Deterministic `GLS-*` item code parser conventions (`_parse_raw_item_code` / `parse_glass_item_code`).
- 6-decimal area balance tolerance (`AREA_BALANCE_TOLERANCE_M2 = 1e-4`).
- Existing `GlassOptimizer` Phase A `job.json` / `result.json` schema and `samples/CJ-0001-*.json` fixtures.
- Existing `cop_parser.py` pure-Python parsers.
- Existing `Cutting Job` `source_sheets` and `pieces` row references (`sales_order`, `sales_order_item`, `glass_specification`, `cut_wip_item`, `final_item`).

## 5. Missing Functionality & Gaps Addressed in OPT-1

- No provider abstraction separating `Manual`, `PackingSolver`, and `COP`.
- No built-in rectangular guillotine cutting solver.
- No placement coordinates (`x`, `y`), rotation tracking, or guillotine cut tree in `OptimizationResult` / child tables.
- No independent validation of overlaps, kerf gaps, trim boundaries, rotation rules, remnant non-overlap, or cut-tree feasibility.
- No material-grouping safeguard preventing incompatible glass types/thicknesses from mixing.
- No fractional-mm safety check (avoiding silent `int()` truncation).

## 6. Potential Conflicts & Protections

- `test_preproduction_source_contract.py` asserts exact invariants on `glass_optimizer.py` (no `frappe.db.commit`, exact count of `"is_private": 1`, presence of `_require_cop_for_optimizer`). Therefore **`glass_optimizer.py` was not modified at all**.
- `glass_optimizer._get_kerf_mm()` previously treated explicit `0` as falsy fallback to `3.0`; OPT-1's `config.py` preserves explicit `0` / `0.0` while leaving `glass_optimizer.py` untouched.
- `stock_posting.py` `build_cutting_repack` was not modified; future OPT-2 will integrate approved Cutting Plan output explicitly.
- Single-company deployment rule enforced via `company` check in `load_optimization_settings`.

## 7. Recommended Integration Points (OPT-2)

- Add a dedicated submittable `Cutting Plan` DocType linked to `Cutting Job` storing `OptimizationInput` fingerprint, provider, `OptimizationResult` JSON, `ValidationReport`, and manual planner approval state.
- Gate Repack #1 auto-population strictly behind an **approved** `Cutting Plan` with `shop_floor_ready = True`.
