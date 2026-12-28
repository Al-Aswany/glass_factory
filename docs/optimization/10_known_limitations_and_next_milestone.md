# 10 — Known Limitations and Recommended Next Milestone (OPT-2)

## Known Limitations in OPT-1

1. **No ERPNext UI / Cutting Plan DocType yet:** OPT-1 deliberately excludes interactive UI, approval workflow, printing, and Repack #1 auto-population.
2. **No DB migration executed on pre-production:** `glass_factory_settings.json` changes live on `feat/glass-cutting-optimization` and require an authorized `bench migrate` when ready to test in Desk.
3. **Remnant cost heuristic:** When explicit `material_cost` is not provided, `PackingSolverProvider` uses a fixed `0.85 × usable_area` factor to prefer existing remnants over full sheets. Real unit valuation rates from ERPNext `Bin` / `Batch` should replace this heuristic in OPT-2.
4. **Anytime optimality proof:** On medium/large jobs, PackingSolver often finds strong feasible incumbents quickly (e.g., 500 pieces at 94.28% yield in 15 s) without proving global optimality inside short time limits. Solutions are conservatively labelled `feasible_incumbent` rather than `proven_optimal`.
5. **NonExact trailing trim depth:** With `CutType.NonExact`, PackingSolver occasionally emits a trailing trim cut at depth `stages + 1`. Shop-floor CNC integration may prefer `CutType.Exact` depending on machine capabilities.
6. **Sub-0.1 mm precision rejected:** Dimensions/kerf/trim finer than `0.1 mm` raise `OptimizationInputError` rather than silently rounding.
7. **Legacy COP limitations preserved:** `CuttingJob.generate_cop_files()` and `process_result()` remain dormant; Phase A `result.json` and `cop_parser` outputs lack guillotine cut trees, so they are always gated `shop_floor_ready = False`.
8. **Single-remnant stock identity:** Future OPT-2 must enforce exact batch-level locking when consuming existing remnants from `Glass Remnants` warehouse.
9. **Defects / blemishes & shaped glass:** PackingSolver defect zones (`add_defect`) and irregular/DXF true-shape nesting are not wired in OPT-1.
10. **GlassOptimizer legacy zero-kerf quirk:** Untouched `glass_optimizer.py` still treats explicit `0` kerf as fallback to `3.0` to preserve existing contracts.

## Recommended OPT-2 Architecture

1. **New `Cutting Plan` DocType (submittable)** linked to `Cutting Job`:
   - Stores `provider`, `input_fingerprint`, serialized `OptimizationInput`, `OptimizationResult`, `ValidationReport`, and SVG preview.
   - Explicit planner review & approval workflow (`Draft` → `Pending Review` → `Approved` / `Rejected`).
   - Hard server guard preventing approval if `is_valid=False`, `is_complete=False`, `shop_floor_ready=False`, or `input_fingerprint` is stale relative to `Cutting Job`.
2. **Batch & Cost Integration**:
   - Feed actual `Batch` valuation rates into `SheetInput.material_cost` and map `Cutting Job Source Sheet` rows deterministically.
3. **Repack #1 Integration**:
   - Drive Repack #1 `Cut WIP`, `Remnant`, and `Scrap` quantities from the **approved** `Cutting Plan`, keeping full backward compatibility with manual Cutting Jobs and GlassOptimizer Phase A.
4. **Desk Cutting Plan Visualizer**:
   - Interactive SVG viewer (zoom/pan, hover tooltips, cut-sequence step playback, printable shop-floor cutting sheet).
5. **Background Queue Execution**:
   - Route long-running PackingSolver calls (`> 5 s` or `> 100` pieces) through Frappe RQ background jobs so Desk HTTP workers are never blocked.
