# OPT-2.5.3 — Final Optimization Remediation

**Branch:** `feat/opt-2-5-actual-cutting-execution`
**Starting Revision:** `7d77935`
**Framework:** Frappe `16.55.2`, ERPNext `16.54.0`, MariaDB, PackingSolver `0.1.1492`
**Status:** Engineering complete on feature branch; **no push, merge, deploy, or production GO**.

---

## 1. Executive Summary

OPT-2.5.3 resolves all three confirmed P1 reporting defects from OPT-2.5.2 live UAT-A (`OPT252-LIVE-001`, `OPT252-LIVE-002`, `OPT252-LIVE-003`), confirms and fixes the P1 soft-allocation double-deduction defect (`OPT252-OBS-001`), hardens A1.4 staged cancellation reliability across backend locking and Desk dialog recovery, and classifies `OPT252-OBS-002` (first Save click closes expanded child row) as a Frappe v16 core `#freeze` backdrop behavior intentionally left unmodified.

All protected modules (`glass_optimizer.py`, `cop_parser.py`, `stock_posting.py`, `stock_valuation.py`, `test_preproduction_source_contract.py`, `samples/`, `docs/optimization/samples/`) remain byte-identical to `7d77935`.

---

## 2. Root Causes and Corrections

### 2.1 `OPT252-LIVE-001` (P1) — Production Progress Report Remnant-Only Posting
- **Root cause:** `get_sales_order_item_stock_progress()` filtered `Stock Entry Detail` strictly on `gf_source_item_role == "Cut WIP"` and `t_warehouse IS SET`. Remnant-only Repack #1 `MAT-STE-2026-00027` (`GF-CUT-2026-00013`) contained 1 raw consumed sheet, 2 recovered remnants, and 3.984 m² scrap — all with `gf_sales_order_item = NULL` and zero Cut WIP rows. `derive_production_stage()` also lacked derived classifications for remnant-only, draft, cancelled, total-material-loss, in-progress, and cancelled-Cutting-Job states.
- **Fix:** Added shared authoritative outcome engine `glass_factory/glass_factory/manufacturing_outcomes.py` (`get_cutting_job_stock_outcomes()`, `is_total_material_loss_job()`, `classify_cutting_job_outcome()`, `get_processing_outcomes_by_cutting_job()`). Extended `cutting_execution.py::get_sales_order_item_demand_summary()` and `report/report_utils.py::derive_production_stage()` with 7 new derived stages:
  - `Execution In Progress`
  - `Cutting Repack Draft`
  - `Cutting Repack Cancelled`
  - `Total Material Loss — Awaiting Finance`
  - `Cutting Posted — Remnants Only`
  - `Cutting Posted — No Usable Output`
  - `Cutting Job Cancelled`
- Updated `glass_production_progress_report.{py,js}` to eliminate per-row DB calls, surface remnant-only Repack #1 vouchers in `cutting_stock_entry`, expose `qty_posted_remnants` and `posted_scrap_area`, preserve `qty_remaining_demand`, and expose the new stage filter options.

### 2.2 `OPT252-LIVE-002` (P1) — Stock Traceability Report False Cut WIP
- **Root cause:** `glass_stock_traceability_report.py` used `.limit(1)` on Sales Orders per spec, never read actual `Stock Entry Detail` outputs, called `derive_production_stage(..., posted_cut_wip_qty=None, use_detailed_stages=False)`, and populated `wip_item`/`wip_warehouse` from spec/settings even when zero Cut WIP stock existed.
- **Fix:** Rewrote `glass_stock_traceability_report.{py,js}` to use batched queries and `manufacturing_outcomes.py`, emitting one row per `(Spec, SO Item, Cutting Job)`, adding `cutting_job`, `processing_job`, `posted_cut_wip_qty`, `posted_remnant_qty`, `posted_remnant_items`, `posted_scrap_area`, and `processing_eligible` (`"No"` when `posted_cut_wip_qty == 0`). Updated `glass_cutting_yield_and_waste_report.py` to reuse `get_cutting_job_stock_outcomes()` with a backward-compatible `_submitted_cutting_se_details` hook.
- **Multi-job SO guarantee:** Job A (remnant-only) and Job B (replacement Cut WIP) remain independently traceable without duplication; `Production Progress` aggregates valid accepted quantities and reports `Remaining Demand = 0` while preserving original commercial quantity.

### 2.3 `OPT252-LIVE-003` (P1) — Physical Batch-Level Remnant Provenance
- **Root cause:** `remnant_inventory.py::_cutting_jobs_for_items()` ran `MAX(creation)` grouped by `(item, gf_cutting_job)` without checking physical batch balance or cancelled status.
- **Verified surviving live pre-production batches (read-only SQL):**
  | Item Code | Warehouse | Surviving Batch | Qty | Value (TZS) | Valuation Basis | Origin Voucher | Origin Job | Origin Date |
  | --- | --- | --- | ---: | ---: | --- | --- | --- | --- |
  | `GLS-CLEAR-8MM-1575X2403-REM` | `Glass Remnants - EML` | `GF-CUT-2026-00006-f2i5di5g98-REM` | 1.0 | 38,515.25 | Batch Ledger | `MAT-STE-2026-00018` | `GF-CUT-2026-00006` | `2026-12-29` |
  | `GLS-CLEAR-8MM-3181X175-REM` | `Glass Remnants - EML` | `GF-CUT-2026-00006-f2imcgbh8e-REM` | 1.0 | 5,665.00 | Batch Ledger | `MAT-STE-2026-00018` | `GF-CUT-2026-00006` | `2026-12-29` |
  | `GLS-CLEAR-8MM-3201X598-REM` | `Glass Remnants - EML` | `GF-CUT-2026-00005-SRC1-REM` | 1.0 | 20,137.52 | Batch Ledger | `MAT-STE-2026-00016` | `GF-CUT-2026-00005` | `2026-12-27` |
  | **Total** | | **3 active batches** | **3.0** | **64,317.77** | | | | |
- **Fix:** Rewrote `remnant_inventory.{py,js}` with `resolve_remnant_batch_provenance()` and `allocate_batch_valuations()`, merging ERPNext v16 `Serial and Batch Bundle` (`tabStock Ledger Entry` → `tabSerial and Batch Bundle` → `tabSerial and Batch Entry`) and legacy direct `SLE.batch_no` (mutually exclusive). Excludes cancelled movements, preserves original manufacturing origin and origin date across warehouse transfers, avoids duplicating `Bin.stock_value`, enforces company isolation and `can_view_costs()` redaction, and displays `Multiple Sources (N batches)` on summary HTML tiles when multiple origins share an Item Code.

### 2.4 `OPT252-OBS-001` (Confirmed P1) — Consumed Soft-Allocation Double Deduction
- **Root cause:** `FrappeStockBackend.get_existing_commitments()` counted `Glass Cutting Plan Allocation.is_active = 1` without deactivating allocations on Repack #1 submission or netting submitted consumption. Live pre-production evidence: `GF-CPLAN-2026-00003` (`GF-CUT-2026-00006`) retained `is_active = 1` even after `MAT-STE-2026-00018` consumed `Glass-8mm00001` (`batch_qty = 0.0`). In addition, Part 2 dropped non-plan commitments while a Draft Repack #1 existed.
- **Fix:** Added `compute_outstanding_allocation_qty()`, `get_submitted_cutting_consumption_by_job_source()`, and atomic idempotent `sync_cutting_job_plan_allocations()` in `optimization/lifecycle.py`. Wired synchronization into `stock_movements.py` (`sync_parent_job_on_stock_entry_submit()` and `on_cancel_stock_entry()`). Updated `optimization/stock_selector.py::get_existing_commitments()` to exclude cancelled jobs, keep Draft Repack #1 reservations, and net submitted Repack #1 consumption out of both plan-backed and non-plan commitments.
- **True concurrency serialization:** Hardened `lock_cutting_job_and_competing_plans()` to lock distinct sorted `Batch` and `Bin` rows (`SELECT ... FOR UPDATE`) **before** any plain `SELECT`, creating a lock barrier prior to MariaDB `REPEATABLE READ` MVCC snapshot creation.

| Stage (3-sheet batch, single job reserving 1) | Physical Qty | Outstanding Allocation | Available Qty |
| --- | ---: | ---: | ---: |
| Initial | 3 | 0 | 3 |
| Plan Approved / Applied | 3 | 1 | 2 |
| Draft Repack #1 | 3 | 1 | 2 |
| Submitted Repack #1 (consumes 1) | 2 | 0 | 2 |
| Repack #1 Cancelled (CJ still active) | 3 | 1 | 2 |
| Cutting Job Cancelled | 3 | 0 | 3 |

### 2.5 A1.4 — Staged Cancellation Reliability
- **Findings:** Pre-production `web.error.log` recorded two `UserWarning: Commit/rollback are disabled during certain events` originating from `stock_movements.py::lock_job()` calling `frappe.db.rollback()` inside `before_cancel`. Frontend `openCancelWithReasonDialog()` lacked an `always()` callback (risking permanently disabled primary button when Frappe `request.js` returns early without calling `error()`) and skipped `reload_doc()` when `frm.is_dirty()` was true.
- **Fix:** Guarded `frappe.db.rollback()` in `lock_job()` with `not getattr(frappe.db, "_disable_transaction_control", 0)`. Hardened `manufacturing_cancellation.py` to acquire fresh-snapshot row locks via `lock_job(...)` before `doc.cancel()`. Added `completed`, `resetControl()`, `always()`, explicit non-`ok` `msgprint`, and `{ forceReload: true }` to `gf_cutting_execution.js::openCancelWithReasonDialog()`.
- **Suite D verification:** Reproduced the 8-step A1.4 scenario with an empty legacy draft `Glass Processing Job` linked to the Cutting Job; cancelling Repack #1 succeeded with zero `UserWarning`s.

### 2.6 `OPT252-OBS-002` (P3) — First Save Click Closes Expanded Child Editor
- **Finding:** Caused by Frappe v16 core `grid_row.js` invoking `frappe.dom.freeze("", "grid-form")` (`#freeze.modal-backdrop.grid-form` positioned over the Save button with click handler calling `toggle_view()`), NOT by `gf_cutting_execution.js`.
- **Decision:** Intentionally **not** overridden to avoid fragile global Frappe core UI patches. Verified via Node UI test that persistence guards never call `preventDefault()`/`stopPropagation()` and `Ctrl+S` flushes uncommitted textarea input.

---

## 3. Verification Summary

- **Python 3.12 isolated + PackingSolver:** `187 passed, 2 skipped`
- **Python 3.14 isolated + PackingSolver:** `187 passed, 2 skipped`
- **PackingSolver integration:** `8 passed`
- **Node UI tests:** `46 passed`
- **OPT-2.5.3 MariaDB integration (`test_opt2_5_3_db_integration`):** `6 passed` (Suites A–E + genuine 2-connection MariaDB concurrency test via `threading.Barrier(2)` racing `approve_cutting_plan` on 1 sheet)
- **OPT-2.5.1 Frappe integration:** `5 passed`
- **Glass reports:** `19 passed` (`2 integration + 17 unit`)
- **Processing Job actions:** `6 passed`
- **Manual MVP contract:** `7 passed`
- **Preproduction source contract:** `13 passed`
- **Static checks:** Ruff (`F,E9,B,C4`), `node --check`, 39 JSON files, `git diff --check`, and 7 protected paths unchanged vs `7d77935`.

> **Validation-site test cleanup note:** All sequential test suites execute inside savepoints and roll back cleanly. On the earlier accidental overlapping run of `test_opt2_5_3_db_integration`, all document tables stayed exact (`SO=299`, `CJ=273`, `PJ=238`, `SE=745`, `Batch=939`, `Bin=32`, `SABB=1676`, `Plans=0`, `Allocs=0`), `SE_WITHOUT_SLE=0`, `ORPHAN_SLE=[]`, and active GL balanced to `0.00`. `SLE`/`GL` baseline counts settled at `1960`/`2639` with clean `POST_CLEAN == PRE_CLEAN` on the subsequent sequential runs.

---

## 4. Deployment Runbook (`upstream`)

Pre-production deployment (only when explicitly authorized):

```bash
# 1. Backup pre-production site first
cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech backup --with-files

# 2. Fetch and fast-forward / checkout approved commit from upstream
cd /home/frappe/frappe-preprod-bench/apps/glass_factory
git fetch upstream
git status -sb

# 3. Migrate, build assets, clear cache
cd /home/frappe/frappe-preprod-bench
bench --site preprod-eagel-glass.stratos-solutions.tech migrate
bench build --app glass_factory
bench --site preprod-eagel-glass.stratos-solutions.tech clear-cache

# 4. Enforce least-privilege nginx asset permissions
chmod 701 apps/glass_factory apps/glass_factory/glass_factory
chmod -R a+rX apps/glass_factory/glass_factory/public

# 5. Restart services
bench restart
```

**Rollback:** Restore the site backup if needed, revert `apps/glass_factory` to `7d77935`, rebuild assets (`bench build --app glass_factory`), re-apply `701`/`a+rX` permissions, clear cache, and restart.

---

## 5. Combined UAT-A Closure & UAT-B Acceptance Checklist

1. Remnant-only Repack #1 (`0` accepted, `N` broken, recovered remnants) shows `Cutting Posted — Remnants Only`, actual voucher link, `Ready for Processing Qty = 0`, `Awaiting Repack Qty = 0`, and preserved `Remaining Demand`.
2. Stock Traceability displays zero Cut WIP, blank `wip_item`, `processing_eligible = No` for remnant-only event, and independent rows for replacement job.
3. Remnant Inventory displays physical batch rows matching `GF-CUT-2026-00006` (`MAT-STE-2026-00018`) and `GF-CUT-2026-00005` (`MAT-STE-2026-00016`) totaling `3.0` pcs / `TZS 64,317.77` with zero cancelled-job attribution.
4. Source selector immediately after Repack #1 submission and fresh reload shows zero double-deduction for consumed sheets; cancelling Repack #1 / Cutting Job restores availability cleanly.
5. Staged cancellation with an empty legacy draft Processing Job linked completes cleanly without stalling or silencing errors.
6. Non-cost roles (`Glass Cutting Operator`) cannot see valuation columns or HTML tile amounts in Remnant Inventory.

---

## 6. Outstanding Business Decisions (Eagle Glass Finance)

1. **Scenario B Total Material Loss (`0` accepted, `0` remnants):** Confirm accounting write-off account and approval workflow for irreversible total sheet loss (currently held at `Total Material Loss — Awaiting Finance`).
2. **Remnant cost-basis policy:** Confirm whether multi-batch warehouse-average fallback (`Warehouse Average` valuation basis when batchwise ledger values do not reconcile to `Bin.stock_value`) meets Finance reporting expectations.
3. **Remnant age basis:** Confirm whether aging from original manufacturing receipt date across warehouse transfers (implemented in OPT-2.5.3) matches Finance obsolescence reporting policy.

---

## 7. UX-1 Engineering Readiness & Existing Manufacturing Lifecycle Contract

### 7.1 Architecture Guardrail Confirmation
- **No UX-1 redesign implemented in OPT-2.5.3.** Operational simplification belongs on `feat/ux-1-operational-simplification` after OPT-2.5.3 completes targeted UAT and merges into `preprod`.
- **Contracts preserved:** All existing frontend and backend RPC signatures remain intact (new report columns/filters and `forceReload` dialog option are strictly additive/backward-compatible).
- **`OPT252-OBS-002`:** Confirmed as Frappe v16 core `grid_row.js` mounting `#freeze.modal-backdrop.grid-form`; zero additional grid-level DOM workarounds introduced.
- **No posting/valuation changes:** `stock_posting.py` and `stock_valuation.py` remain byte-identical to `7d77935`.
- **Concurrent allocation safety:** Verified by genuine 2-connection MariaDB concurrency test `TestOPT253GenuineConcurrency.test_suite_c_genuine_concurrent_approve_on_one_sheet` (`Batch`/`Bin` `FOR UPDATE` locks acquired before any plain `SELECT`).

### 7.2 Framework Cancellation Overrides Preservation
- `hooks.py` (`override_whitelisted_methods` for `frappe.desk.form.linked_with.get_submitted_linked_docs` and `cancel_all_linked_docs`) delegates to `manufacturing_cancellation.py`.
- `glass_manufacturing_cancel_ignore_doctypes(doctype, name)` returns `None` for all non-Glass documents — including ordinary `Stock Entry` records where `gf_created_by_glass_factory != 1` or `gf_glass_stock_flow` is not in `("Raw to Cut WIP", "Cut WIP to Final")` — passing calls through untouched to `frappe.desk.form.linked_with`.
- `public/js/stock_entry_glass.js` sets `frm.ignore_doctypes_on_cancel_all` and exposes `Cancel with Reason` strictly when `cint(frm.doc.gf_created_by_glass_factory) === 1` and flow is a Glass repack.
- Verified by `test_opt2_5_staged_cancellation.py::test_link_discovery_excludes_upstream_and_preserves_ordinary_stock_entries` (DB) and `test_cutting_execution_ui.mjs` (JS).

### 7.3 Existing Manufacturing Lifecycle Matrix

Role sets defined in `glass_factory/glass_factory/authorization.py`:
- `OPTIMIZATION_PLANNER_ROLES`: `System Manager`, `Glass Manager`, `Glass Production Planner`
- `EXECUTION_OPERATOR_ROLES`: `System Manager`, `Glass Manager`, `Glass Production Planner`, `Glass Cutting Operator`
- `EXECUTION_REOPEN_ROLES`: `System Manager`, `Glass Manager`, `Glass Production Planner`
- `CUTTING_STOCK_ROLES`: `System Manager`, `Glass Manager`, `Glass Stock User`, `Glass Cutting Operator`
- `PROCESSING_STOCK_ROLES`: `System Manager`, `Glass Manager`, `Glass Stock User`, `Glass Processing Operator`
- `COST_VIEW_ROLES`: `System Manager`, `Glass Manager`, `Glass Production Planner`

| DocType / State | Available Actions | Required Roles / Perms | Required Inputs & Key Validations | Confirmation Dialog | Inventory / GL Boundary |
| --- | --- | --- | --- | --- | --- |
| `Cutting Job` (`Draft / Not Started`) | `Fetch Glass Pieces`, OPT-2 `Suggest Sources` / `Run` / `Approve` / `Apply` / `Clear Plan`, `Initialize Actual Execution`, `View Layout` | Doc `write`; OPT-2 actions require `OPTIMIZATION_PLANNER_ROLES`; `Initialize` requires `EXECUTION_OPERATOR_ROLES` | Saved draft; valid `source_sheets` & `pieces`; `expected_modified` token on OPT-2/execution mutations | `Initialize Actual Execution` (defaults `use_planned_as_actual = 0`), `Apply Preview` (checkbox), `Clear Plan` | None (soft allocations only on `Glass Cutting Plan Allocation`) |
| `Cutting Job` (`Draft / In Progress`) | `Confirm Cutting Execution`, `Review Execution Summary`, `Initialize Actual Execution` (overwrite) | `EXECUTION_OPERATOR_ROLES` + Doc `write` (`read` for summary) | Whole non-negative `qty_cut`/`qty_broken`; mandatory `broken_reason` when `qty_broken > 0`; mandatory `variance_reason` on `Modified`, `Damaged / Lost`, `Additional Recovery` remnants; `assert_cutting_job_handoff_valid()`; `expected_modified` | `Confirm Cutting Execution` (cost-stripped summary HTML + required checkbox); overwrite checkbox for re-init | None (locks execution fingerprint; stock unchanged) |
| `Cutting Job` (`Draft / Confirmed`) | `Review Execution Summary`, `Reopen Execution`, standard `Submit` | `Reopen` requires `EXECUTION_REOPEN_ROLES` + Doc `write`; `Submit` requires Doc `submit` | `actual_remnants` & `piece_sheet_allocations` locked read-only; reopen requires non-empty `reason`, no linked Repack #1 / Processing Job, and SO demand lock check | `Reopen Execution` (mandatory reason) | None until Repack #1 `Stock Entry.submit()` |
| `Cutting Job` (`Submitted / Ready for Cutting`, no SE / draft SE / cancelled SE) | `Create Cutting Stock Movement`, `Submit Cutting Stock Movement`, `Recover Cancelled Movement` (if linked SE `docstatus=2`), `Cancel with Reason`, `Review Execution Summary` | Stock actions require `CUTTING_STOCK_ROLES` + Doc `write` (`Stock Entry` insert/submit uses scoped `ignore_permissions=True` after authority check); cancel requires `can_cancel` | `assert_cutting_job_handoff_valid()`; `assert_execution_confirmed_for_posting()` (blocks Scenario B total loss); batch validation; `lock_job()` + `guard_linked_movement()`; cancel requires `reason` and no active downstream PJ/SE | `Cancel with Reason` (mandatory reason, `always()` recovery, `forceReload: true`) | **Posts inventory & GL** exclusively on Repack #1 `Stock Entry.submit()` (`Raw to Cut WIP`) |
| `Cutting Job` (`Submitted / Cut Stock Posted` or `Processing Started`) | `Start Processing`, `Complete Job`, `Cancel with Reason` (blocked if downstream PJ/SE active), `Review Execution Summary` | Doc `write`; `Glass Processing Job` `create` for `Start Processing`; `can_cancel` for cancel | Accepted & posted Cut WIP > 0 (`eligible_processing_qty_for_piece`); cancel blocked until downstream Repack #2, active PJ, and Repack #1 are cancelled | `Cancel with Reason` | Existing Repack #1 SLE/GL remain until cancelled |
| `Cutting Job` (`Cancelled`) | Read-only audit | Doc `read` | None (allocations deactivated, SO preserved) | None | Fully reversed prior to CJ cancel |
| `Glass Processing Job` (`Empty Legacy Draft`) | `Resolve Empty Legacy Draft` (`unlink` / `delete`) | Doc `write` / `delete` | Empty `inputs`/`outputs`/`operations`, no `linked_stock_entry`; does not block Repack #1 cancel | `Resolve Empty Legacy Draft` (`action` + optional `reason`) | None |
| `Glass Processing Job` (`Submitted / Ops Pending or In Progress`) | Dynamic single next action via `get_valid_actions()`: `Start <Op>` / `Complete <Op>`, `Cancel with Reason` | Doc `write`; `can_cancel` for cancel | Operation sequence tracked per row; cancel blocked if Repack #2 submitted | `Cancel with Reason` (mandatory reason) | None until Repack #2 `Stock Entry.submit()` |
| `Glass Processing Job` (`Submitted / Ops Complete`, no SE / draft SE / cancelled SE) | `Create Final Stock Movement`, `Submit Final Stock Movement`, `Recover Cancelled Movement` (if linked SE `docstatus=2`), `Cancel with Reason` | Stock actions require `PROCESSING_STOCK_ROLES` + Doc `write` (`ignore_permissions=True` after authority check) | `_validate_operations_completed()`; `lock_job()` + `guard_linked_movement()`; whole positive piece qty matching SO Item | `Cancel with Reason` | **Posts inventory & GL** exclusively on Repack #2 `Stock Entry.submit()` (`Cut WIP to Final`) |
| `Glass Processing Job` (`Submitted / Final Stock Posted`) | `Complete Job`, `Cancel with Reason` (blocked if Repack #2 active) | Doc `write`; `can_cancel` for cancel | Cancel blocked until Repack #2 is cancelled | `Cancel with Reason` | Existing Repack #2 SLE/GL remain |
| `Glass Processing Job` (`Completed` / `Cancelled`) | Read-only audit (`Cancel with Reason` if `docstatus=1`) | Doc `read` / `can_cancel` | None | `Cancel with Reason` (if submitted) | Existing Repack #2 SLE/GL (or reversed) |
| `Stock Entry` (`Submitted Repack #1` / `Repack #2`) | `Cancel with Reason`; `Start Processing` (Repack #1 only) | `can_cancel("Stock Entry")` | Scoped ignore lists exclude upstream SO/CJ/PJ; downstream delivery/remnant consumption blockers enforced | `Cancel with Reason` (mandatory reason) | Reverses only this voucher's SLE/GL on cancel |

### 7.4 Reusable Services for Future UX-1 "Record Cutting Results" Dialog
- **Execution initialization:** `cutting_execution.initialize_actual_execution()`, `initialize_execution_on_job()`, `extract_plan_execution_blueprint()`.
- **Actual piece quantities & breakage reasons:** `reconcile_cutting_execution()`, `sync_execution_totals_on_job()`, `resolve_piece_planned_qty()`, `is_whole_nonnegative_int()`, `guard_server_managed_execution_fields()`, `gf_cutting_execution.js::refreshLocalExecutionTotals()`, `validateExecutionReasonsBeforeSave()`.
- **Remnant resizing & lost remnant handling:** `_validate_inventory_remnant_row()`, `_fits_on_sheet()`, `_load_remnant_thresholds()`, `reconcile_cutting_execution()` (`Recovered`, `Modified`, `Damaged / Lost`, `Additional Recovery` with mandatory `variance_reason`).
- **Execution summary:** `cutting_execution.get_execution_summary()`, `build_execution_summary_payload()`, `gf_cutting_execution.js::buildSummaryHtml()` (cost-stripped).
- **Confirmation:** `cutting_execution.confirm_cutting_execution()` (`lock_job`, `check_expected_modified`, `assert_cutting_job_handoff_valid`, `sync_execution_totals_on_job(strict_for_confirm=True)`, `compute_execution_fingerprint`).
- **Reopening:** `cutting_execution.reopen_cutting_execution()` (`require_execution_reopen_access`, guards Repack #1/PJ existence, `lock_sales_order_items`, `get_sales_order_item_demand_summary`).
- **Stock movement creation & submission:** `CuttingJob.create_repack_stock_entry()`, `CuttingJob.submit_repack_stock_entry()`, `CuttingJob.recover_cancelled_stock_movement()`, `GlassProcessingJob.create_repack_stock_entry()`, `GlassProcessingJob.submit_repack_stock_entry()`, `GlassProcessingJob.recover_cancelled_stock_movement()`, `stock_posting.build_cutting_repack()` / `build_processing_repack()`, `stock_movements.lock_job()` / `guard_linked_movement()` / `mark_posted_after_submit()`.

### 7.5 Feasibility Finding — Optional Future Atomic Posting Action (Doc Only, Not Implemented)
**Verdict: Feasible using existing services with zero changes to `stock_posting.py` or `stock_valuation.py`.**

- **Single server-side transaction & rollback on failure:** Zero `frappe.db.commit()` calls exist in `cutting_execution.py`, `cutting_job.py`, `glass_processing_job.py`, `stock_posting.py`, or `stock_movements.py`. Any exception rolls back the entire Frappe HTTP request transaction atomically.
- **Create + submit reuse:** Both `CuttingJob.submit_repack_stock_entry()` and `GlassProcessingJob.submit_repack_stock_entry()` already auto-call `create_repack_stock_entry()` when `linked_stock_entry` is empty, submit the created `Stock Entry`, and run `mark_posted_after_submit()` in the same request.
- **Permissions & accounting policy:** Enforced via `require_stock_movement_authority()`, `assert_execution_confirmed_for_posting()` (preserves Scenario B total-loss Finance gate), and `GlassStockEntryMixin` (`stock_valuation.py`).
- **Idempotency & duplicate protection:** Enforced via `lock_job()` (`SELECT ... FOR UPDATE`), `guard_linked_movement()`, and `submitted_movements()` checks (never recreates a cancelled movement).
- **Requirements for UX-1 (`feat/ux-1-operational-simplification` only):**
  1. Require explicit user confirmation dialog plus server-side `confirmed=1` and `expected_modified` check under `lock_job()`.
  2. Keep existing two-step endpoints (`create_repack_stock_entry` / `submit_repack_stock_entry`) intact for backward compatibility.
  3. If optionally combining draft `Cutting Job.submit()` + Repack #1 posting, call `job.submit()` inside the same locked transaction before creating/submitting Repack #1 (`lock_job()` already skips rollback once `transaction_writes > 0`).
