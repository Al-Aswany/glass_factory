# 12 — OPT-2.3 Apply Plan Reconciliation, Draft Validation, Print Recovery & UX Hotfixes

Milestone **OPT-2.3** resolves the confirmed live browser UAT blockers on `feat/glass-cutting-optimization` starting from revision `7008f86f95818ae9e527255e73abfc9e3102260f`, preserving all protected files (`glass_optimizer.py`, `cop_parser.py`, `stock_posting.py`, `stock_valuation.py`, `test_preproduction_source_contract.py`, and existing COP samples/JSON contracts) and leaving all live UAT reproduction records untouched.

## 1. Root Causes

### 1.1 Apply Plan Source-Sheet Protection vs. Draft Area Validation Deadlock (`J01`, `P02`)
1. `lifecycle.py` intentionally blocked Apply when unmapped manual source row `SRC-001` (`GLS-CLEAR-8MM-3201X2601`, batch `Glass-8mm00001`) existed in `source_sheets`, because protected `stock_posting.py` maps `SHEET-001..NNN` positionally against `source_sheets` and falls back to `source.qty_consumed` for unmapped rows.
2. When the planner tried to remove `SRC-001` and save the draft with `qty_required=4`, `qty_assigned=0`, `qty_cut=0`, `source_sheets=[]`, save failed with:
   `Area balance error: Produced (3.840000 m²) + Remnant (0.000000 m²) exceeds Raw Input (0.000000 m²).`
   Two defects caused explicit `0` to be replaced with `4`:
   - `cutting_area.py` checked `not in (None, 0, "")` instead of distinguishing missing values (`None` / `""`) from explicit numeric zero (`0`).
   - `cutting_job.py` used Python `or` fallbacks (`qty_cut or qty_assigned or qty_required`).
   This made demand-only pre-planning drafts impossible and created a deadlock when manual source sheets existed.

### 1.2 Workshop Print Formats & Stale Preview (`N03`, `N04`)
- Read-only inspection of `tabPrint Format` on both `preprod-eagel-glass.stratos-solutions.tech` and `glass-factory-validation.local` confirmed that `Cutting Job Cut Map Pack` and `Cutting Job Piece Labels` both had `standard="Yes"`, `custom_format=1`, `disabled=0`, `print_format_type="Jinja"`, and `modified="2026-12-28 23:25:00.000000"`.
- Commit `8d63343` updated the `"html"` field in the Print Format JSON files to call the safe wrappers (`render_cut_map_pack_print_format` / `render_piece_labels_print_format`) **without bumping `"modified"`**. Frappe skips re-importing standard JSON records whose timestamp has not changed, so both databases continued executing the strict operational endpoints (`render_cut_map_pack` / `render_piece_labels`).
- When an approved-but-unapplied plan raised `PermissionError`, Frappe's `PrintView.get_print_html` (`apps/frappe/frappe/printing/page/print/print.js`) only ran its success callback when `if (!r.exc)`, leaving the previously rendered Standard preview visible underneath the newly selected workshop format name.

### 1.3 Visualizer Zoom, Cut Clarity & Remnant Suitability (`H02`)
- `layout_visualizer.js` previously had no explicit zoom percentage readout, disabled states at min/max bounds, drag-to-pan, resize refit, or cut-parent section highlighting.
- Two different vertical cuts at `1210 mm` (`C4` and `C5` on distinct parent rectangles in `GF-CPLAN-2026-00001`) lacked parent rectangle and subpanel context in cut tables and SVG highlighting.
- `stock_selector.py` ranked compatible-material remnants (such as `3201 × 598 mm` against `1200 × 800 mm` required pieces) without evaluating physical fit after trim and rotation constraints.

### 1.4 Historical Area Consistency (`I02`) & Settings Normalization (`B09`)
- **I02:** Read-only inspection of submitted `GF-CUT-2026-00005` (`MAT-STE-2026-00016`) confirmed exact 6-decimal reconciliation (`8.325801 - 6.000000 - 1.914198 = 0.411603`, posted scrap `0.412000`, diff `-0.000397`, handled by OPT-2.1). The remaining inconsistency was in `glass_cutting_yield_and_waste_report.py`, where OPT-2 applied drafts with `qty_cut = 0` did not fall back to `optimization_placed_pieces`.
- **B09:** Frappe's `Document.update_single()` deletes and re-inserts all `tabSingles` keys on save (normal framework behavior). In addition, `settings_validation.py` and `glass_factory_settings.js` unnecessarily mutated untouched blank `default_waste_percent` / `default_sheet_area_m2` values to `0`.

## 2. Planning Quantity Semantics (Fix A)

`cutting_area.py` adds `is_missing_qty()`, `resolve_piece_quantities()`, and `is_demand_only_planning_draft()` so explicit numeric `0` always stays `0`:

| Concept | Calculation |
|---|---|
| `total_required_area_m2` | Sum of `piece_area × qty_required` |
| `total_assigned_area_m2` | Sum of `piece_area × qty_assigned` (preserving explicit `0`) |
| `total_planned_area_m2` | Active optimizer placed pieces when `optimization_status == "Imported"`, otherwise assigned/planned demand |
| `actual_produced_area_m2` | Sum of `piece_area × qty_cut` (preserving explicit `0`); `0` on demand-only drafts |

A document qualifies for the **demand-only planning draft** exception only when **all** of the following hold:
- `docstatus == 0`
- `source_sheets` is empty
- No actual produced output (`actual_produced_area_m2 == 0`, `qty_cut == 0`)
- No declared remnants or physical scrap output
- No applied optimization plan (`applied_cutting_plan` empty and `optimization_status != "Imported"`)
- No linked Stock Entry / manufacturing result

Strict material balance validation remains fully active whenever source sheets exist, actual output/remnants/scrap are declared, a plan is applied, a Stock Entry is prepared/posted, or the Cutting Job is submitted (`before_submit()` requires pieces, sources, and `qty_assigned > 0`).

New fields on `Cutting Job`:
- `total_required_area_m2` (read-only Float)
- `gf_reconciled_sources_snapshot_json` (hidden Text, cleared on `before_insert` / amend)

## 3. Manual Source Reconciliation Rules (Fix B)

During Apply Plan Preview, `classify_and_reconcile_sources()` classifies every existing `source_sheets` row deterministically (never by dimensions alone — checks company, item code, warehouse, batch, dimensions, material compatibility, source role, physical qty, stock UOM, ownership, existing consumption links, and manual production data):

1. `generated_same_plan` — unchanged row owned by the same plan (`reuse_existing`)
2. `generated_earlier_plan` — unchanged row owned by a prior plan (`replace_generated`)
3. `manual_exact_match` — manual row matching one projected `SHEET-NNN` unambiguously (`adopt_manual`)
4. `adopted_manual_previous` — previously adopted manual row (`adopt_manual` or `replace_manual`)
5. `manual_replace_eligible` — non-matching eligible manual row (`replace_manual`, snapshot saved)
6. `cop_controlled` — protected COP workflow row (`block_conflict`)
7. `conflict_or_ambiguous` — ambiguous duplicate match, tampered generated row, unexpected owner, or incompatible physical production/remnant/consumption data (`block_conflict`)

Auto-calculated waste mirroring `raw_area - produced_area` (like live `GF-CUT-2026-00006` `SRC-001` having `calculated_waste_area_m2 = scrap_qty = 4.485801`) is distinguished from explicit manual production/remnant overrides so `SRC-001` is adoptable as an exact physical match for `SHEET-001`.

### Structured Server-Side Confirmation Contract
- `reconcile_manual_sources=True` alone **never** authorizes overwriting manual rows.
- `validate_reconciliation_confirmation()` requires a structured `reconciliation` payload matching the server-rebuilt preview:
  - `cutting_job`, `plan_name`, `plan_revision`, `plan_digest`
  - `doc_modified` (document version guard)
  - `source_sheets_fingerprint` (SHA-256 of existing source rows)
  - `preview_fingerprint` (SHA-256 of the entire server preview)
  - `confirmed_actions` (exact row keys and proposed actions requiring confirmation)
- Any stale preview, changed row, missing confirmation, or unresolved conflict aborts Apply.

## 4. Ownership, Restoration & Lifecycle

New hidden fields on `Cutting Job Source Sheet`:
- `gf_source_ownership` (`Select`: `""` / `manual` / `generated` / `adopted_manual`)
- `gf_original_row_snapshot` (JSON snapshot of original manual fields)

### Atomic Apply
- Acquires row locks before the idempotency check (prevents double-click and concurrent apply races).
- Revalidates permissions, draft/unposted state, approval revision, input fingerprint, plan digest, preview fingerprint, live stock availability, soft allocation conflicts, independent geometry, and positional Repack #1 compatibility.
- Builds the complete final state in memory, validates, and saves the Cutting Job **once** inside a database savepoint (full rollback on any failure; zero intermediate source-less saves; zero manual commits).
- Records a cost-free audit comment containing plan ID, revision, user, timestamp, and row actions (no valuation/cost data).
- Repeat Apply on an already-applied matching plan is idempotent (no duplicate rows, allocations, or audit comments).

### Clear Plan & Restoration
- Removes unchanged rows exclusively created by the plan (`gf_source_ownership == "generated"`).
- Restores original adopted manual rows (`adopted_manual`) from `gf_original_row_snapshot` and restores eligible replaced manual rows from `gf_reconciled_sources_snapshot_json`.
- Protects manually modified generated rows with an explicit conflict instead of deleting them.
- Previews `rows_to_restore` in the Clear Plan dialog before committing.
- Runs inside a savepoint with full rollback on error; if the cleared job becomes a demand-only draft (`source_sheets == []`), it saves cleanly.
- Keeps the Cutting Job at `docstatus = 0` with zero Stock Entry, SLE, GL Entry, Batch, or Stock Reservation Entry side effects.

## 5. Print Eligibility & Synchronization

### Safe Wrappers
`_render_workshop_print_format_safe()` in `optimization/api.py` wraps both `render_cut_map_pack_print_format` and `render_piece_labels_print_format`:
- Distinguishes blocked eligibility states: `no_plan`, `missing_plan`, `candidate_plan`, `approved_unapplied`, `cleared_plan`, `superseded_plan`, `stale_plan`, `invalidated_plan`, `ineligible_plan`.
- Returns self-contained blocked HTML (`"Workshop documents are unavailable. Approve and apply a valid cutting plan before printing."`) containing **no** SVG diagram, barcode, QR code, cutting instruction, valuation data, or stale content.
- Preserves genuine `PermissionError` and unexpected rendering exceptions.
- Keeps underlying `render_cut_map_pack` / `render_piece_labels` endpoints strict.

### Synchronization & Stale-Preview Guard
- Bumped `"modified"` to `"2026-12-29 12:00:00.000000"` in both `cutting_job_cut_map_pack.json` and `cutting_job_piece_labels.json`.
- Added idempotent migration patch `glass_factory/patches/v0_0/sync_workshop_print_formats.py` (registered in `glass_factory/patches.txt`): updates only standard/legacy uncustomized workshop formats, skips unexpected customer customizations safely, creates no duplicates, and leaves unrelated formats untouched.
- Added `glass_factory/public/js/gf_cutting_print_guard.js` (imported in `glass_factory.bundle.js`): scoped strictly to `Cutting Job` PrintView; clears stale iframe content immediately on format switch, aborts superseded requests, ignores out-of-order responses, and renders a clean blocked notice on request failure.

## 6. Visualizer, Cut Clarity & Remnant Suitability

- `layout_visualizer.js` (`window.glass_factory.layout_visualizer_ui`): `MIN_ZOOM=0.25`, `MAX_ZOOM=4.0`, `ZOOM_STEP=0.25`, live `%` readout, disabled Zoom Out/In buttons at limits, Fit to screen, Reset to 100%, drag-to-pan, resize re-fit, clean sheet-tab resets, and clickable cut-row/SVG highlighting with `.gf-cut-parent-highlight`.
- `svg_renderer.py` & `print_renderer.py`: added `format_cut_instruction_row()` displaying `Cut ID | Seq | Stage | Orientation | Pos (mm) | Kerf (mm) | Parent Section | Subpanels (mm)`, staggered `C{seq}` badges, and consistent unique piece identifiers (`#idx placement_id` / `Trace UID`).
- `stock_selector.py`: added `evaluate_source_piece_fit()` checking usable dimensions after edge trim and rotation allowance; prioritizes physically suitable sources and labels unsuitable remnants `"Cannot fit any required piece."` while defaulting their selected quantity to `0` in `openSourceSelector`.

## 7. Regression Tests & Exact Reference Geometry

New tests cover:
- Python: `glass_factory/glass_factory/optimization/tests/test_opt2_3_reconciliation_and_hotfixes.py` (demand-only drafts, explicit zeros, exact `GF-CPLAN-2026-00001` geometry fixture with `3201×2601`, kerf `3`, trim `10`, 4× `1200×800`, remnants `2403×975` & `775×2581`, cuts `C1–C5`, reconciliation, confirmation bypass rejection, Clear restoration, idempotency, savepoint rollback, both print wrappers across all states, remnant suitability, `I02` yield report consistency, `B09` settings preservation, and idempotent Print Format sync patch).
- Node: `glass_factory/glass_factory/tests/js/test_cutting_optimization_ui.mjs` (reconciliation summary/table/checkbox/payload) and `glass_factory/glass_factory/tests/js/test_layout_visualizer_and_print_guard.mjs` (zoom bounds/fit/reset/cut highlight and Cutting Job print guard).

```bash
# Python 3.14 & 3.12 isolated suites
PYTHONPATH=. /tmp/opt2_preflight/venv_py314/bin/pytest -q glass_factory/glass_factory/optimization/tests/ glass_factory/glass_factory/tests/test_preproduction_source_contract.py
PYTHONPATH=. /tmp/opt2_preflight/venv_py312/bin/pytest -q glass_factory/glass_factory/optimization/tests/ glass_factory/glass_factory/tests/test_preproduction_source_contract.py

# Node UI tests
node --test glass_factory/glass_factory/tests/js/*.mjs

# JS syntax checks
node --check glass_factory/public/js/gf_cutting_optimization.js \
  glass_factory/public/js/gf_cutting_print_guard.js \
  glass_factory/public/js/glass_factory.bundle.js \
  glass_factory/glass_factory/report/layout_visualizer/layout_visualizer.js \
  glass_factory/glass_factory/doctype/glass_factory_settings/glass_factory_settings.js
```

## 8. Deployment Requirements (Execute Separately — Not Run by Agent)

1. Verify clean local commit on `feat/glass-cutting-optimization` and push to `upstream` (not `origin`).
2. Take full database backups of both `preprod-eagel-glass.stratos-solutions.tech` and `glass-factory-validation.local`.
3. Run `bench --site <site> migrate` on each site to add the new schema fields and run `sync_workshop_print_formats`.
4. Verify `tabPrint Format` `modified` equals `2026-12-29 12:00:00.000000` and templates invoke `render_cut_map_pack_print_format` / `render_piece_labels_print_format`.
5. Rebuild frontend assets (`FRAPPE_DOCKER_BUILD=1 bench build --app glass_factory --force`), re-apply least-privilege permissions (`701` on `apps/glass_factory` and `apps/glass_factory/glass_factory`, `a+rX` on `glass_factory/public` only), clear cache, and restart preprod services only.

## 9. Targeted Live Browser Retest Scenarios

1. **Demand-only draft:** Create a new Cutting Job (do not reuse `GF-CUT-2026-00006`), add 4× `1200×800`, set `qty_assigned=0`, `qty_cut=0`, leave `source_sheets=[]`, save → succeeds with `total_required_area_m2 = 3.84`, `actual produced = 0`.
2. **Source reconciliation & Apply (`J01`, `P02`):** Add manual `SRC-001`, generate plan, approve, open Apply Plan Preview → `SRC-001` shown as exact match (`adopt_manual`) for `SHEET-001`; Apply button disabled until confirmation checkbox checked; Apply atomically → stays Draft, re-Apply is idempotent.
3. **Clear Plan restoration:** Clear the applied plan → original manual `SRC-001` restored, soft allocations released, zero Stock Entry/SLE/GL/Batch created.
4. **Print recovery (`N03`, `N04`):** Select `Cutting Job Cut Map Pack` and `Cutting Job Piece Labels` on an approved-but-unapplied job → blocked notice only (no stale Standard preview, no SVG/barcode/costs); after Apply → full operational cut map & piece labels render.
5. **Layout Visualizer (`H02`):** Verify `%` indicator, disabled Zoom Out at minimum zoom, Zoom In/Out, Fit, Reset, pan, sheet tab switching, and clicking `C4`/`C5` highlights the correct parent rectangle.
6. **Remnant suitability:** In Source Selector, verify `3201×598 mm` is flagged `"Cannot fit any required piece."` with default qty `0` and ranked after physically suitable sources.
7. **Yield report (`I02`) & Settings (`B09`):** Open Glass Cutting Yield and Waste Report for an applied draft and verify Settings save leaves unrelated blank fields unchanged.

## 10. Known Limitations

- Automated tests in this session ran without a live ERPNext database or RQ worker (shared sites were strictly read-only). Full transaction locking, migration patch execution, asset serving, and live browser printing/PDF rendering require the targeted live UAT retest after deployment.
- Fractional-mm reusable remnants remain explicitly blocked on Apply until protected `batch_utils.ensure_remnant_batch()` supports fractional dimensions.
- Soft allocations remain advisory outside Glass Factory (no ERPNext `Stock Reservation Entry` documents are created).
- Editing files directly in the active `frappe-preprod-bench` checkout while `gunicorn --preload` and RQ workers are running means Python/JS changes are not live until the planned deployment rebuild/restart step.
